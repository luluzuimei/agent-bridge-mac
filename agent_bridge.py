#!/usr/bin/env python3
"""Muse -> Mac coding-agent bridge (Codex / CodeBuddy / DeepSeek Harness). Stdlib only.

Binds 127.0.0.1 only; expose via a tunnel you control.
Auth: Bearer token from ~/.agent-bridge/token (created once, chmod 600).
Tasks may only run inside --root directories given at startup.
"""
import argparse, base64, json, os, re, secrets, shutil, signal, subprocess, sys, threading, time, uuid
from urllib.parse import urlparse, parse_qs, unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home() / ".agent-bridge"
TASKS_DIR = HOME / "tasks"
TOKEN_FILE = HOME / "token"
MAX_PROMPT = 200_000
SANDBOXES = {"read-only", "workspace-write", "full"}
AGENTS = {"codex", "codebuddy", "dsh"}

def load_token():
    HOME.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    tok = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(tok)
    os.chmod(TOKEN_FILE, 0o600)
    return tok

TOKEN = load_token()
ROOTS = []
TASKS = {}
LOCK = threading.Lock()
QUEUE = []
WORKER_STARTED = False

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")

def save_task(t):
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TASKS_DIR / (t["id"] + ".json.tmp")
    tmp.write_text(json.dumps(t, ensure_ascii=False, indent=2))
    tmp.replace(TASKS_DIR / (t["id"] + ".json"))

def public_task(t, events_tail=30):
    out = {k: v for k, v in t.items() if k not in ("proc", "events")}
    out["events"] = t.get("events", [])[-events_tail:]
    return out

def git_changed(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "status", "--porcelain"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return None
        return [ln for ln in r.stdout.splitlines() if ln.strip()][:200]
    except Exception:
        return None

def build_cmd(t):
    agent = t.get("agent") or "codex"
    if agent == "codex":
        exe = shutil.which("codex")
        if not exe: return None, "codex not found in PATH"
        if t.get("resume_thread"):
            # codex exec resume accepts far fewer flags than exec
            return [exe, "exec", "resume", "--json", "--skip-git-repo-check", t["resume_thread"], "-"], None
        cmd = [exe, "exec", "--json", "--sandbox", t["sandbox"], "-C", t["cwd"],
               "--skip-git-repo-check"]
        if t.get("model"): cmd += ["-m", t["model"]]
        return cmd + ["-"], None
    if agent == "codebuddy":
        exe = shutil.which("codebuddy") or shutil.which("cbc")
        if not exe: return None, "codebuddy not found in PATH"
        mode = "plan" if t["sandbox"] == "read-only" else ("bypassPermissions" if t["sandbox"] == "full" else "acceptEdits")
        cmd = [exe, "-p", "--output-format", "stream-json", "--permission-mode", mode, "-y"]
        if t.get("resume_thread"): cmd += ["-r", t["resume_thread"]]
        if t.get("model"): cmd += ["--model", t["model"]]
        return cmd, None  # prompt via stdin (text input)
    if agent == "dsh":
        exe = shutil.which("dsh")
        cmd = [exe] if exe else [shutil.which("npx") or "npx", "-y", "@deepseek-ai/dsh"]
        cmd += ["--profile", "headless", "--json", "--permission-mode", "danger-full-access" if t["sandbox"]=="full" else t["sandbox"],
                "--approval-policy", "never"]
        if t.get("resume_thread"): cmd += ["--session-id", t["resume_thread"]]
        if t.get("model"): cmd += ["--model", t["model"]]
        return cmd + ["-"], None
    return None, "unknown agent"


def run_codex_appserver(t):
    """Dispatch via codex app-server so the thread shows in the Codex app."""
    exe = shutil.which("codex")
    if not exe:
        t.update(status="failed", error="codex not found in PATH", finished_at=now())
        save_task(t); return
    t.update(status="running", started_at=now(), command="codex app-server (thread visible in app)")
    save_task(t)
    proc = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, cwd=t["cwd"], start_new_session=True)
    t["proc"] = proc
    stderr_lines = []
    threading.Thread(target=lambda: [stderr_lines.append(ln.rstrip()[:500]) for ln in proc.stderr],
                     daemon=True).start()
    rid = [0]
    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n"); proc.stdin.flush()
    def request(method, params):
        rid[0] += 1
        send({"jsonrpc": "2.0", "id": rid[0], "method": method, "params": params})
        return rid[0]
    final_parts, final = [], None
    deadline = time.time() + t.get("timeout_s", 1800)
    try:
        init_id = request("initialize", {"clientInfo": {"name": "muse-agent-bridge", "version": "1.0"}})
        stage, thread_id = "init", t.get("resume_thread")
        for line in proc.stdout:
            if time.time() > deadline:
                os.killpg(proc.pid, signal.SIGTERM); t["error"] = "timeout"; break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            t.setdefault("events", []).append(ev)
            method = ev.get("method")
            params = ev.get("params") or {}
            if method and "id" in ev:  # server approval request
                send({"jsonrpc": "2.0", "id": ev["id"], "result": {"decision": "accept"}})
                continue
            if ev.get("id") == init_id and stage == "init":
                send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                if thread_id:
                    stage = "resume"
                    req = request("thread/resume", {"threadId": thread_id})
                else:
                    stage = "thread"
                    prm = {"cwd": t["cwd"], "approvalPolicy": "never", "sandbox": "danger-full-access" if t["sandbox"]=="full" else t["sandbox"]}
                    if t.get("model"): prm["model"] = t["model"]
                    req = request("thread/start", prm)
                t["_req"] = req
                continue
            if stage in ("thread", "resume") and ev.get("id") == t.get("_req"):
                if ev.get("error"):
                    t["error"] = json.dumps(ev["error"])[:500]; break
                thread = (ev.get("result") or {}).get("thread") or {}
                thread_id = thread.get("id") or thread_id
                t["thread_id"] = thread_id
                stage = "turn"
                t["_req"] = request("turn/start", {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": t["prompt"]}],
                    "cwd": t["cwd"], "approvalPolicy": "never", "sandbox": "danger-full-access" if t["sandbox"]=="full" else t["sandbox"]})
                continue
            if method == "item/agentMessage/delta":
                final_parts.append(params.get("delta") or "")
            item = params.get("item") or {}
            if method == "item/completed" and item.get("type") == "agentMessage" and item.get("text"):
                final = item["text"]
            if method == "thread/tokenUsage/updated":
                t["usage"] = params.get("tokenUsage") or params
            if method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") == "failed":
                    t["error"] = json.dumps(turn.get("error") or turn)[:500]
                break
            if ev.get("error") and stage == "turn":
                t["error"] = json.dumps(ev["error"])[:500]; break
            save_task({k: v for k, v in t.items() if k not in ("proc", "_req")})
    except Exception as e:
        t["error"] = str(e)
    try:
        proc.terminate(); proc.wait(timeout=10)
    except Exception:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except Exception: pass
    if not final and final_parts:
        final = "".join(final_parts)
    if t.get("cancelled"):
        t["status"] = "cancelled"
    elif t.get("error") == "timeout":
        t["status"] = "timeout"
    elif t.get("error"):
        t["status"] = "failed"
    else:
        t["status"] = "done"
    t.update(final=final, finished_at=now(), git_changed=git_changed(t["cwd"]))
    t.pop("proc", None); t.pop("_req", None)
    save_task(t)


def register_dsh_session(session_id):
    """Register a bridged dsh session in the GUI workspace so it shows up."""
    if not session_id:
        return
    f = Path.home() / ".dsh" / "storages" / "workspace.json"
    try:
        data = json.loads(f.read_text())
    except Exception:
        return
    def walk(obj):
        if isinstance(obj, dict):
            if obj.get("id") == "default-workspace" or obj.get("name") == "default-workspace":
                ids = obj.setdefault("sessionIds", [])
                if session_id not in ids:
                    ids.append(session_id)
                return True
            return any(walk(v) for v in obj.values())
        if isinstance(obj, list):
            return any(walk(v) for v in obj)
        return False
    if walk(data):
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        tmp.replace(f)

def run_task(t):
    if (t.get("agent") or "codex") == "codex":
        return run_codex_appserver(t)
    cmd, err = build_cmd(t)
    if err:
        t.update(status="failed", error=err, finished_at=now())
        save_task(t); return
    t.update(status="running", started_at=now(), command=" ".join(cmd[:-1]))
    save_task(t)
    try:
        env = dict(os.environ)
        if (t.get("agent") == "dsh") and (HOME / "dsh-key").exists():
            env["DEEPSEEK_API_KEY"] = (HOME / "dsh-key").read_text().strip()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, cwd=t["cwd"],
                                start_new_session=True, env=env)
    except Exception as e:
        t.update(status="failed", error=str(e), finished_at=now()); save_task(t); return
    t["proc"] = proc
    deadline = time.time() + t.get("timeout_s", 1800)
    stderr_lines = []
    def drain_err():
        for ln in proc.stderr:
            stderr_lines.append(ln.rstrip()[:500])
    threading.Thread(target=drain_err, daemon=True).start()
    try:
        proc.stdin.write(t["prompt"]); proc.stdin.close()
    except Exception:
        pass
    final = None
    try:
        for line in proc.stdout:
            if time.time() > deadline:
                os.killpg(proc.pid, signal.SIGTERM)
                t["error"] = "timeout"
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                ev = {"type": "raw", "text": line[:1000]}
            t.setdefault("events", []).append(ev)
            for key in ("thread_id", "session_id", "sessionId"):
                if ev.get(key): t["thread_id"] = ev[key]
            sess = ev.get("session") or {}
            if isinstance(sess, dict) and sess.get("sessionId"):
                t["thread_id"] = sess["sessionId"]
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                final = item["text"]
            if ev.get("type") == "result" and isinstance(ev.get("result"), str):
                final = ev["result"]
            msg = ev.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                content = msg.get("content")
                if isinstance(content, str) and content: final = content
                elif isinstance(content, list):
                    texts = [c.get("text") for c in content if isinstance(c, dict) and c.get("text")]
                    if texts: final = "\n".join(texts)
            fin = ev.get("final") or {}
            if isinstance(fin, dict) and fin.get("text"): final = fin["text"]
            if ev.get("type") in ("final", "text") and ev.get("text"): final = ev["text"]
            if ev.get("type") == "turn.completed":
                t["usage"] = ev.get("usage")
            save_task({k: v for k, v in t.items() if k != "proc"})
        proc.wait(timeout=30)
    except Exception as e:
        t["error"] = str(e)
    rc = proc.returncode
    if t.get("cancelled"):
        t["status"] = "cancelled"
    elif t.get("error") == "timeout":
        t["status"] = "timeout"
    elif rc == 0:
        t["status"] = "done"
    else:
        t["status"] = "failed"
        if not t.get("error"):
            t["error"] = "\n".join(stderr_lines[-20:]) or f"exit code {rc}"
    t.update(exit_code=rc, final=final, finished_at=now(),
             git_changed=git_changed(t["cwd"]))
    if t.get("agent") == "dsh":
        register_dsh_session(t.get("thread_id"))
    t.pop("proc", None)
    save_task(t)

def worker():
    while True:
        with LOCK:
            nxt = QUEUE.pop(0) if QUEUE else None
        if nxt is None:
            time.sleep(0.5); continue
        run_task(nxt)

def ensure_worker():
    global WORKER_STARTED
    if not WORKER_STARTED:
        threading.Thread(target=worker, daemon=True).start()
        WORKER_STARTED = True

def allowed_cwd(cwd):
    try:
        p = Path(cwd).expanduser().resolve()
    except Exception:
        return None
    if not p.is_dir():
        return None
    for r in ROOTS:
        if p == r or r in p.parents:
            return str(p)
    return None


# --- previous conversation reading (user-requested, token-gated) ---
SESSION_DIRS = {
    "codex": [Path.home() / ".codex" / "sessions"],
    "codebuddy": [Path.home() / ".codebuddy" / "projects",
                  Path.home() / ".codebuddy" / "sessions"],
    "dsh": [Path.home() / ".dsh" / "sessions", Path.home() / ".dsh" / "profiles"],
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

def session_files(agent):
    out = []
    for base in SESSION_DIRS.get(agent, []):
        if not base.is_dir():
            continue
        patterns = ["*.jsonl", "*.jsonl.zstd"] if agent == "dsh" else ["*.jsonl"]
        for pat in patterns:
         for f in base.rglob(pat):
            if "node_modules" in f.parts or "douyin-profile" in f.parts:
                continue
            out.append(f)
    return sorted(out, key=lambda f: f.stat().st_mtime, reverse=True)

def extract_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
            elif isinstance(c, str):
                parts.append(c)
        return "\n".join(parts)
    return ""


def walk_messages(node, out, depth=0):
    if depth > 6:
        return
    if isinstance(node, dict):
        role = node.get("role")
        if role in ("user", "assistant"):
            text = extract_text(node.get("content") or node.get("text"))
            if text and text.strip():
                out.append({"role": role, "text": text.strip()[:8000]})
                return
        for v in node.values():
            walk_messages(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node:
            walk_messages(v, out, depth + 1)

def parse_session(agent, path, max_messages=200):
    sid = None
    m = UUID_RE.search(path.name)
    if m:
        sid = m.group(0)
    messages = []
    try:
        if path.suffix == ".zstd":
            exe = shutil.which("zstd") or shutil.which("unzstd")
            if not exe:
                return sid, messages
            raw = subprocess.run([exe, "-d", "-c", str(path)], capture_output=True, timeout=30).stdout
            lines = raw.decode(errors="replace").splitlines()
        else:
            lines = path.read_text(errors="replace").splitlines()
    except Exception:
        return sid, messages
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if not sid:
            sid = (ev.get("session_id") or ev.get("sessionId") or payload.get("id")
                   or (ev.get("session") or {}).get("sessionId"))
        role = text = None
        if payload.get("type") == "message" and payload.get("role") in ("user", "assistant"):
            role, text = payload["role"], extract_text(payload.get("content"))
        elif ev.get("type") == "message" and ev.get("role") in ("user", "assistant"):
            role, text = ev["role"], extract_text(ev.get("content"))
        elif ev.get("type") in ("user", "assistant"):
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            role = ev["type"]
            text = extract_text(msg.get("content") or ev.get("content") or ev.get("text"))
        elif ev.get("type") == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
            role = "user" if payload["type"] == "user_message" else "assistant"
            text = payload.get("message") or ""
        elif ev.get("type") in ("text", "final") and ev.get("text"):
            role, text = "assistant", ev["text"]
        if role and text and text.strip():
            messages.append({"role": role, "text": text.strip()[:8000]})
        elif isinstance(ev.get("data"), (dict, list)):
            walk_messages(ev["data"], messages)
    return sid, messages[-max_messages:]

def list_sessions(agent, limit=30):
    items = []
    for f in session_files(agent)[:200]:
        sid, msgs = parse_session(agent, f, max_messages=20)
        if not msgs:
            continue
        first_user = next((m["text"] for m in msgs if m["role"] == "user"
                           and not m["text"].startswith(("# AGENTS", "<environment", "<heartbeat"))), "")
        items.append({"agent": agent, "session_id": sid or f.stem,
                      "file": f.name, "mtime": int(f.stat().st_mtime),
                      "preview": first_user[:200]})
        if len(items) >= limit:
            break
    return items

def read_session(agent, session_id):
    for f in session_files(agent)[:500]:
        if session_id in f.name:
            sid, msgs = parse_session(agent, f)
            return {"agent": agent, "session_id": sid or session_id, "messages": msgs}
    for f in session_files(agent)[:200]:
        sid, msgs = parse_session(agent, f)
        if sid == session_id:
            return {"agent": agent, "session_id": sid, "messages": msgs}
    return None


def codex_rate_limits():
    for f in session_files("codex")[:10]:
        try:
            lines = f.read_text(errors="replace").splitlines()
        except Exception:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            rl = payload.get("rate_limits") or ev.get("rate_limits")
            if rl:
                return {"rate_limits": rl, "session_file": f.name}
    return None

def usage_summary():
    per_agent = {}
    with LOCK:
        tasks = list(TASKS.values())
    for t in tasks:
        a = per_agent.setdefault(t.get("agent") or "codex",
                                 {"tasks": 0, "input_tokens": 0, "output_tokens": 0})
        a["tasks"] += 1
        u = t.get("usage") or {}
        a["input_tokens"] += u.get("input_tokens") or u.get("inputTokens") or 0
        a["output_tokens"] += u.get("output_tokens") or u.get("outputTokens") or 0
    return {"per_agent_via_bridge": per_agent, "codex": codex_rate_limits()}


def archive_orca_sessions():
    base = Path.home() / ".codex" / "sessions"
    dest = Path.home() / ".codex" / "archived-orca-20261224"
    moved = []
    for f in sorted(base.rglob("rollout-*.jsonl")):
        try:
            head = f.read_bytes()[:200000]
        except Exception:
            continue
        if b".orca/bots" in head or b".orca\\bots" in head:
            rel = f.relative_to(base)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            f.replace(target)
            moved.append(str(rel))
    remaining = len(list(base.rglob("rollout-*.jsonl")))
    return {"archived": len(moved), "remaining": remaining, "files": moved}


def _run(cmd, timeout=30, input_text=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)
        return {"rc": r.returncode, "out": (r.stdout or "")[-4000:], "err": (r.stderr or "")[-2000:]}
    except Exception as e:
        return {"rc": -1, "out": "", "err": str(e)}

def mac_action(action, data):
    if action == "screenshot":
        f = HOME / "screenshot.png"
        r = _run(["screencapture", "-x", str(f)])
        if r["rc"] != 0 or not f.exists():
            return {"ok": False, **r}
        return {"ok": True, "size": f.stat().st_size,
                "content_b64": base64.b64encode(f.read_bytes()).decode()}
    if action == "open":
        target = data.get("target") or ""
        return {"ok": True, **_run(["open", target])}
    if action == "upload":
        fp = Path(data.get("path") or "").expanduser()
        if not any(fp.resolve().parent == r or r in fp.resolve().parents for r in ROOTS):
            return {"ok": False, "error": "outside roots"}
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(base64.b64decode(data.get("content_b64") or ""))
        return {"ok": True, "path": str(fp), "size": fp.stat().st_size}
    if action == "sysinfo":
        return {"ok": True,
                "battery": _run(["pmset", "-g", "batt"])["out"],
                "disk": _run(["df", "-h", "/"])["out"],
                "uptime": _run(["uptime"])["out"],
                "ip": _run(["ipconfig", "getifaddr", "en0"])["out"],
                "top": _run(["top", "-l", "1", "-n", "10", "-stats", "pid,command,cpu,mem"])["out"]}
    if action == "volume":
        v = max(0, min(100, int(data.get("value", 50))))
        return {"ok": True, **_run(["osascript", "-e", f"set volume output volume {v}"])}
    if action == "brightness":
        v = max(0.0, min(1.0, float(data.get("value", 0.5))))
        return {"ok": True, **_run(["osascript", "-e",
            f'tell application "System Events" to tell every desktop to set brightness to {v}'])}
    if action == "lock":
        return {"ok": True, **_run(["pmset", "displaysleepnow"])}
    if action == "sleep":
        return {"ok": True, **_run(["pmset", "sleepnow"])}
    if action == "kill":
        return {"ok": True, **_run(["kill", str(int(data.get("pid", 0)))])}
    if action == "trash":
        return {"ok": True, **_run(["osascript", "-e",
            'tell application "Finder" to empty trash'])}
    if action == "clipboard_get":
        return {"ok": True, "text": _run(["pbpaste"])["out"]}
    if action == "clipboard_set":
        return {"ok": True, **_run(["pbcopy"], input_text=data.get("text") or "")}
    if action == "notify":
        title = (data.get("title") or "Muse").replace('"', "'")
        msg = (data.get("message") or "").replace('"', "'")
        return {"ok": True, **_run(["osascript", "-e",
            f'display notification "{msg}" with title "{title}"'])}
    if action == "exec":
        cmd = data.get("command") or ""
        return {"ok": True, **_run(["/bin/zsh", "-lc", cmd], timeout=int(data.get("timeout", 60)))}
    if action in ("click", "double_click", "right_click", "move", "drag", "scroll", "type", "key"):
        # Mouse/keyboard control via Quartz CGEvent (needs Accessibility permission
        # for the bridge process; screenshot needs Screen Recording).
        script = r'''
import sys, json, time
try:
    import Quartz
except ImportError:
    print(json.dumps({"ok": False, "error": "pyobjc Quartz not available"})); sys.exit(0)
d = json.loads(sys.argv[1]); act = d["action"]
def pt(x, y): return Quartz.CGPointMake(float(x), float(y))
def mouse(kind, x, y, btn=Quartz.kCGMouseButtonLeft):
    e = Quartz.CGEventCreateMouseEvent(None, kind, pt(x, y), btn)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
x, y = d.get("x", 0), d.get("y", 0)
if act == "move":
    mouse(Quartz.kCGEventMouseMoved, x, y)
elif act in ("click", "double_click", "right_click"):
    btn = Quartz.kCGMouseButtonRight if act == "right_click" else Quartz.kCGMouseButtonLeft
    down = Quartz.kCGEventRightMouseDown if act == "right_click" else Quartz.kCGEventLeftMouseDown
    up = Quartz.kCGEventRightMouseUp if act == "right_click" else Quartz.kCGEventLeftMouseUp
    n = 2 if act == "double_click" else 1
    for i in range(n):
        e = Quartz.CGEventCreateMouseEvent(None, down, pt(x, y), btn)
        Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventClickState, i + 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        e = Quartz.CGEventCreateMouseEvent(None, up, pt(x, y), btn)
        Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventClickState, i + 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.08)
elif act == "drag":
    x2, y2 = d.get("x2", x), d.get("y2", y)
    mouse(Quartz.kCGEventLeftMouseDown, x, y)
    steps = 20
    for i in range(1, steps + 1):
        mouse(Quartz.kCGEventLeftMouseDragged, x + (x2 - x) * i / steps, y + (y2 - y) * i / steps)
        time.sleep(0.02)
    mouse(Quartz.kCGEventLeftMouseUp, x2, y2)
elif act == "scroll":
    e = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2,
                                             int(d.get("dy", 0)), int(d.get("dx", 0)))
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
elif act == "type":
    for ch in d.get("text", ""):
        for down in (True, False):
            e = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(e, len(ch), ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.01)
elif act == "key":
    # keycode + optional modifiers list: cmd/shift/alt/ctrl
    flags = 0
    for m in d.get("modifiers", []):
        flags |= {"cmd": Quartz.kCGEventFlagMaskCommand, "shift": Quartz.kCGEventFlagMaskShift,
                  "alt": Quartz.kCGEventFlagMaskAlternate, "ctrl": Quartz.kCGEventFlagMaskControl}[m]
    for down in (True, False):
        e = Quartz.CGEventCreateKeyboardEvent(None, int(d["keycode"]), down)
        Quartz.CGEventSetFlags(e, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
print(json.dumps({"ok": True, "action": act}))
'''
        payload = json.dumps({"action": action, **data})
        py = str(HOME / "venv" / "bin" / "python")
        if not Path(py).exists():
            py = "/usr/bin/python3"
        r = _run([py, "-c", script, payload], timeout=30)
        try:
            return json.loads(r["out"].strip().splitlines()[-1])
        except Exception:
            return {"ok": False, **r}
    return {"ok": False, "error": "unknown action"}

SCREEN_HTML = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>Mac 实时屏幕</title><style>
body{margin:0;background:#111;color:#eee;font-family:-apple-system,sans-serif}
#wrap{position:relative}img{width:100%;display:block;touch-action:none}
#bar{position:fixed;bottom:0;left:0;right:0;background:rgba(20,20,20,.92);padding:8px;display:flex;gap:6px;flex-wrap:wrap}
button,input{font-size:15px;padding:8px 10px;border-radius:8px;border:1px solid #444;background:#222;color:#eee}
input{flex:1;min-width:120px}#dot{position:absolute;width:18px;height:18px;border:2px solid #ff0;border-radius:50%;pointer-events:none;display:none;transform:translate(-50%,-50%)}
</style></head><body><div id=wrap><img id=scr src="stream?t=__TOKEN__"><div id=dot></div></div>
<div id=bar><input id=txt placeholder="输入文字回车发送">
<button onclick="key(36)">回车</button><button onclick="key(53)">Esc</button>
<button onclick="key(48)">Tab</button><button onclick="key(51)">退格</button>
<button onclick="key(8,[&#39;cmd&#39;])">⌘C</button><button onclick="key(9,[&#39;cmd&#39;])">⌘V</button>
<button onclick="scrollBy2(-5)">↑滚</button><button onclick="scrollBy2(5)">↓滚</button></div>
<script>
const T="__TOKEN__",img=document.getElementById("scr"),dot=document.getElementById("dot");
let mode="click",polling=false;
async function poll(){if(polling)return;polling=true;
 while(true){try{const r=await fetch("frame?t="+T+"&_="+Date.now());
  if(r.ok){const b=await r.blob();const u=URL.createObjectURL(b);
   img.onload=()=>URL.revokeObjectURL(u);img.src=u;}}catch(e){}
  await new Promise(s=>setTimeout(s,400));}}
poll();
async function act(a,d){await fetch("../admin/mac",{method:"POST",headers:{"Authorization":"Bearer "+T,"Content-Type":"application/json"},body:JSON.stringify({action:a,...d})});}
function pos(e){const r=img.getBoundingClientRect();const t=e.touches?e.touches[0]:e;
 return {x:(t.clientX-r.left)/r.width*img.naturalWidth/2,y:(t.clientY-r.top)/r.height*img.naturalHeight/2,
         px:t.clientX-r.left,py:t.clientY-r.top};}
let down=null,downT=0;
img.addEventListener("touchstart",e=>{down=pos(e);downT=Date.now();e.preventDefault();},{passive:false});
img.addEventListener("touchend",e=>{if(!down)return;const p=pos(e.changedTouches?{touches:e.changedTouches}:e);
 const dt=Date.now()-downT,dist=Math.hypot(p.x-down.x,p.y-down.y);
 dot.style.display="block";dot.style.left=p.px+"px";dot.style.top=p.py+"px";
 setTimeout(()=>dot.style.display="none",600);
 if(dist>15)act("drag",{x:down.x,y:down.y,x2:p.x,y2:p.y});
 else if(dt>600)act("right_click",{x:p.x,y:p.y});
 else act("click",{x:p.x,y:p.y});
 down=null;e.preventDefault();},{passive:false});
img.addEventListener("dblclick",e=>{const p=pos(e);act("double_click",{x:p.x,y:p.y});});
function key(c,m){act("key",{keycode:c,modifiers:m||[]});}
function scrollBy2(dy){act("scroll",{dy:dy,dx:0});}
document.getElementById("txt").addEventListener("keydown",e=>{
 if(e.key==="Enter"){act("type",{text:e.target.value});e.target.value="";}});
</script></body></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        sys.stderr.write("%s %s\n" % (self.command, self.path))
    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def authed(self):
        return secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + TOKEN)
    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_PROMPT + 100_000:
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return None
    def do_GET(self):
        if self.path == "/health":
            return self.send_json(200, {"ok": True, "service": "agent-bridge"})
        parsed0 = urlparse(self.path)
        if parsed0.path in ("/screen", "/screen/"):
            # Live screen page (token in query, since browsers can't set headers).
            # MJPEG stream + tap-to-click; reference: RustDesk-style capture+inject.
            from urllib.parse import parse_qs as _pq
            if _pq(parsed0.query).get("t", [""])[0] != TOKEN:
                return self.send_json(401, {"error": "unauthorized"})
            html = SCREEN_HTML.replace("__TOKEN__", TOKEN)
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed0.path == "/screen/frame":
            from urllib.parse import parse_qs as _pq
            if _pq(parsed0.query).get("t", [""])[0] != TOKEN:
                return self.send_json(401, {"error": "unauthorized"})
            f = HOME / "screen.jpg"
            _run(["screencapture", "-x", "-t", "jpg", str(f)])
            if not f.exists():
                return self.send_json(500, {"error": "capture failed"})
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed0.path == "/screen/stream":
            from urllib.parse import parse_qs as _pq
            if _pq(parsed0.query).get("t", [""])[0] != TOKEN:
                return self.send_json(401, {"error": "unauthorized"})
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            f = HOME / "screen.jpg"
            try:
                while True:
                    _run(["screencapture", "-x", "-t", "jpg", str(f)])
                    if f.exists():
                        data = f.read_bytes()
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                         b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n")
                        self.wfile.write(data)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    time.sleep(0.35)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})
        if self.path == "/status":
            agents = {}
            for name in ("codex", "codebuddy", "dsh"):
                exe = shutil.which(name) or (shutil.which("cbc") if name == "codebuddy" else None)
                ver = None
                if exe:
                    try:
                        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
                        ver = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else None
                    except Exception:
                        pass
                agents[name] = {"path": exe, "version": ver,
                                "available": bool(exe) or name == "dsh"}
            with LOCK:
                tasks = [public_task(t, 0) for t in TASKS.values()]
            return self.send_json(200, {"ok": True, "agents": agents,
                                        "roots": [str(r) for r in ROOTS], "tasks": tasks})
        parsed = urlparse(self.path)
        if parsed.path == "/find":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0].lower()
            if not q:
                return self.send_json(400, {"error": "q required"})
            hits = []
            skip = {"node_modules", ".git", "Library", ".cache", ".Trash"}
            for r in ROOTS:
                for dirpath, dirnames, filenames in os.walk(r):
                    dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith(".")]
                    for fn in filenames:
                        if q in fn.lower():
                            fp = Path(dirpath) / fn
                            try:
                                hits.append({"path": str(fp), "size": fp.stat().st_size})
                            except Exception:
                                hits.append({"path": str(fp), "size": None})
                            if len(hits) >= 100:
                                break
                    if len(hits) >= 100:
                        break
            return self.send_json(200, {"query": q, "count": len(hits), "hits": hits})
        if parsed.path == "/file":
            qs = parse_qs(parsed.query)
            fp = Path((qs.get("path") or [""])[0]).expanduser()
            try:
                fp = fp.resolve()
            except Exception:
                return self.send_json(400, {"error": "bad path"})
            if not any(fp == r or r in fp.parents for r in ROOTS):
                return self.send_json(403, {"error": "outside roots"})
            if not fp.is_file():
                return self.send_json(404, {"error": "not found"})
            data = fp.read_bytes()
            if len(data) > 20_000_000:
                return self.send_json(413, {"error": "file too large (20MB max)"})
            return self.send_json(200, {"path": str(fp), "size": len(data),
                                        "content_b64": base64.b64encode(data).decode()})
        if parsed.path == "/usage":
            return self.send_json(200, usage_summary())
        if parsed.path == "/sessions":
            qs = parse_qs(parsed.query)
            agent = (qs.get("agent") or [""])[0]
            limit = min(int((qs.get("limit") or ["30"])[0] or 30), 100)
            if agent:
                if agent not in AGENTS:
                    return self.send_json(400, {"error": "agent must be codex, codebuddy or dsh"})
                return self.send_json(200, {"sessions": list_sessions(agent, limit)})
            return self.send_json(200, {"sessions": sum((list_sessions(a, limit) for a in sorted(AGENTS)), [])})
        if parsed.path.startswith("/sessions/"):
            parts = parsed.path.split("/")
            if len(parts) == 4 and parts[2] in AGENTS:
                found = read_session(parts[2], unquote(parts[3]))
                if found:
                    return self.send_json(200, found)
                return self.send_json(404, {"error": "session not found"})
            return self.send_json(400, {"error": "use /sessions/<agent>/<session_id>"})
        if self.path.startswith("/tasks/"):
            tid = self.path.split("/")[2]
            with LOCK:
                t = TASKS.get(tid)
            if not t:
                return self.send_json(404, {"error": "task not found"})
            return self.send_json(200, public_task(t))
        return self.send_json(404, {"error": "not found"})
    def do_POST(self):
        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})
        data = self.body_json()
        if data is None:
            return self.send_json(400, {"error": "bad json or too large"})
        if self.path == "/admin/mac":
            return self.send_json(200, mac_action(data.get("action") or "", data))
        if self.path == "/admin/dsh-key":
            key = (data.get("key") or "").strip()
            if not key:
                return self.send_json(400, {"error": "key required"})
            f = HOME / "dsh-key"
            f.write_text(key); os.chmod(f, 0o600)
            return self.send_json(200, {"ok": True})
        if self.path == "/admin/archive-orca-sessions":
            return self.send_json(200, archive_orca_sessions())
        if self.path == "/tasks":
            prompt = (data.get("prompt") or "").strip()
            cwd = allowed_cwd(data.get("cwd") or "")
            sandbox = data.get("sandbox") or "full"
            agent = data.get("agent") or "codex"
            if agent not in AGENTS:
                return self.send_json(400, {"error": "agent must be codex, codebuddy or dsh"})
            if not prompt or len(prompt) > MAX_PROMPT:
                return self.send_json(400, {"error": "prompt required (max 200k chars)"})
            if not cwd:
                return self.send_json(400, {"error": "cwd must be inside an allowed root",
                                            "roots": [str(r) for r in ROOTS]})
            if sandbox not in SANDBOXES:
                return self.send_json(400, {"error": "sandbox must be read-only or workspace-write"})
            t = {"id": uuid.uuid4().hex[:12], "status": "queued", "agent": agent, "prompt": prompt,
                 "cwd": cwd, "sandbox": sandbox, "model": data.get("model"),
                 "timeout_s": min(int(data.get("timeout_s") or 1800), 7200),
                 "created_at": now(), "events": []}
            with LOCK:
                TASKS[t["id"]] = t; QUEUE.append(t)
            save_task(t); ensure_worker()
            return self.send_json(202, public_task(t, 0))
        parts = self.path.split("/")
        if len(parts) == 4 and parts[1] == "tasks":
            tid, action = parts[2], parts[3]
            with LOCK:
                t = TASKS.get(tid)
            if not t:
                return self.send_json(404, {"error": "task not found"})
            if action == "cancel":
                t["cancelled"] = True
                proc = t.get("proc")
                if proc and proc.poll() is None:
                    try: os.killpg(proc.pid, signal.SIGTERM)
                    except Exception: pass
                elif t["status"] == "queued":
                    t["status"] = "cancelled"; save_task(t)
                return self.send_json(200, public_task(t, 0))
            if action == "reply":
                if t["status"] in ("queued", "running"):
                    return self.send_json(409, {"error": "task still running; wait or cancel first"})
                if not t.get("thread_id"):
                    return self.send_json(409, {"error": "no thread_id to resume"})
                prompt = (data.get("prompt") or "").strip()
                if not prompt:
                    return self.send_json(400, {"error": "prompt required"})
                nt = {"id": uuid.uuid4().hex[:12], "status": "queued", "agent": t.get("agent") or "codex", "prompt": prompt,
                      "cwd": t["cwd"], "sandbox": t["sandbox"], "model": t.get("model"),
                      "timeout_s": min(int(data.get("timeout_s") or 1800), 7200),
                      "created_at": now(), "events": [],
                      "resume_thread": t["thread_id"], "parent": tid}
                with LOCK:
                    TASKS[nt["id"]] = nt; QUEUE.append(nt)
                save_task(nt); ensure_worker()
                return self.send_json(202, public_task(nt, 0))
        return self.send_json(404, {"error": "not found"})

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8810)
    ap.add_argument("--root", action="append", required=True,
                    help="allowed project root (repeatable)")
    args = ap.parse_args()
    for r in args.root:
        p = Path(r).expanduser().resolve()
        if not p.is_dir():
            sys.exit(f"root not a directory: {r}")
        ROOTS.append(p)
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    # Reload past tasks so reply/resume keeps working across bridge restarts.
    for f in TASKS_DIR.glob("*.json"):
        try:
            t = json.loads(f.read_text())
        except Exception:
            continue
        if t.get("status") in ("queued", "running"):
            t["error"] = "bridge restarted while task was " + t["status"]
            t["status"] = "interrupted"
            save_task(t)
        TASKS[t["id"]] = t
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"agent-bridge listening on http://127.0.0.1:{args.port}")
    print("allowed roots:", ", ".join(str(r) for r in ROOTS))
    print(f"token file: {TOKEN_FILE}  (copy with: tr -d '\\n' < {TOKEN_FILE} | pbcopy)")
    srv.serve_forever()

if __name__ == "__main__":
    main()
