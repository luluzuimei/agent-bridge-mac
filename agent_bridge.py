#!/usr/bin/env python3
"""Muse -> Mac coding-agent bridge (Codex / CodeBuddy / dsh / Grok / Gemini / Antigravity / Doubao Work / Claude / Devin / Bailian). Stdlib only.

Binds 127.0.0.1 only; expose via a tunnel you control.
Auth: Bearer token from ~/.agent-bridge/token (created once, chmod 600).
Tasks may only run inside --root directories given at startup.
"""
import argparse, base64, json, os, plistlib, re, secrets, shlex, shutil, signal, sqlite3, subprocess, sys, threading, time, uuid
from datetime import datetime
from urllib.parse import urlparse, parse_qs, unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# AGENT_BRIDGE_HOME isolates a probe process from the production task store.
HOME = Path(os.environ.get("AGENT_BRIDGE_HOME") or (Path.home() / ".agent-bridge"))
TASKS_DIR = HOME / "tasks"
TOKEN_FILE = HOME / "token"
MAX_PROMPT = 200_000
SANDBOXES = {"read-only", "workspace-write", "full"}
AGENT_ORDER = ("codex", "codebuddy", "dsh", "grok", "gemini", "antigravity", "doubao-work", "claude", "devin", "bailian")
AGENTS = set(AGENT_ORDER)
AGENT_ALIASES = {"agy": "antigravity", "bl": "bailian",
                 "doubao_work": "doubao-work", "doubaowork": "doubao-work"}
AGENT_BINS = {
    "codex": ("codex",),
    "codebuddy": ("codebuddy", "cbc"),
    "dsh": ("dsh",),
    "grok": ("grok",),
    "gemini": ("gemini",),
    "antigravity": ("agy",),
    "claude": ("claude",),
    "devin": ("devin",),
    "bailian": ("bl",),
}
AGENT_FALLBACK_PATHS = {
    "grok": [Path.home() / ".local" / "bin" / "grok"],
    "gemini": [Path("/opt/homebrew/bin/gemini")],
    "antigravity": [Path("/opt/homebrew/bin/agy"), Path.home() / ".local" / "bin" / "agy"],
    "claude": [Path.home() / ".local" / "bin" / "claude"],
    "devin": [Path.home() / ".local" / "bin" / "devin"],
    "bailian": [Path.home() / ".local" / "npm-global" / "bin" / "bl",
                Path.home() / ".local" / "bin" / "bl"],
}
# Devin CLI has no subscription-quota command. Dispatch uses this Claude UID unless
# the task `model` field or the DEVIN_MODEL environment variable overrides it.
DEVIN_DEFAULT_MODEL = "claude-opus-5-6-medium"
DEVIN_DB = Path.home() / ".local" / "share" / "devin" / "cli" / "sessions.db"
# Volcengine Ark API fallback for the doubao-work agent. The real DoubaoWork
# desktop client (com.work.pc.doubao) is installed but requires QR/phone login,
# so the bridge dispatches through Ark's doubao-seed chat API instead.
DOUBAO_WORK_CLIENT_PATHS = [Path("/Applications/DoubaoWork.app")]
DOUBAO_WORK_ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
DOUBAO_WORK_ARK_MODEL = "doubao-seed-2-1-lite-260915"
DOUBAO_WORK_SESSION_NOTE = (
    "doubao-work 走火山方舟 API 兜底（API 版，不是豆包工作桌面客户端）。"
    "桌面客户端 /Applications/DoubaoWork.app 已安装但停在登录弹窗（需飞书/手机号/扫码登录）。"
    "API 没有服务端会话，续聊由桥把上文重新放进同一次请求，conversation=simulated。"
)
DOUBAO_WORK_SYSTEM_PROMPT = (
    "你是 agent 桥里的 doubao-work agent，通过火山方舟 API 调用豆包 Seed 模型"
    "（这是 API 版，不是豆包工作桌面客户端）。"
    "你可以回答问题、分析、写作、给代码建议，但没有本地文件、桌面或工具调用能力；"
    "不要声称已读写本地文件或执行命令，需要改文件/跑命令时请在回答里说明由主会话或用户执行。"
    "任务完成后桥会自动把结果写回共享记忆库。回答用中文，先给结论，简洁清楚；"
    "禁止输出任何 API key、token 或密码。"
)
# Where each agent's conversation actually lives / is visible. Kept factual so the
# caller knows whether a bridge task will show up in an app, a CLI, or only on disk.
AGENT_VISIBILITY = {
    "codex": "Codex app (app-server thread) + ~/.codex/sessions",
    "codebuddy": "CodeBuddy CLI session store (~/.codebuddy/projects|sessions); no desktop app thread sync",
    "dsh": "DSH GUI workspace (default-workspace) + ~/.dsh/sessions",
    "grok": "Grok CLI session store (~/.grok/sessions/<encoded-cwd>/<session-id>); visible to `grok sessions list` and `/resume`; no separate desktop app thread sync",
    "gemini": "Gemini CLI session store (~/.gemini/tmp/<project>/chats/session-*.jsonl); visible via `gemini --list-sessions` / `-r`; not a desktop app conversation",
    "antigravity": "agy CLI conversation store (~/.gemini/antigravity-cli + ~/.gemini/antigravity); print-mode sessions may not appear in `agy conversations list` or the Antigravity desktop app unless include-headless is enabled",
    "doubao-work": "Volcengine Ark chat completions API, doubao-seed-2-1-lite-260915 (API fallback, NOT the DoubaoWork desktop client; the client /Applications/DoubaoWork.app is installed but needs QR/phone login); conversations are bridge-saved (simulated)",
    "claude": "Claude Code CLI session store (~/.claude/projects/<encoded-cwd>/<session-id>.jsonl); visible via `claude --resume`; Claude Desktop app chats are separate",
    "devin": "Devin CLI session store (~/.local/share/devin/cli/sessions.db); visible via `devin list` in the task cwd and `devin --resume <session_id>`; Devin Desktop chats may be separate",
    "bailian": "Tool agent. bl 2.27.1 has no local persistent chat session. Natural language is one `bl text chat` call; reply replays prior turns (conversation=simulated). `flow-agent call --session-id` and `managed-agent session send` are real server sessions but need an existing app or agents.yaml; the bridge does not create either.",
}
MEMORY_ROOT = Path.home() / "Projects" / "agent-memory"
BAILIAN_CHAT_MODEL = "qwen-flash"
BAILIAN_SESSION_NOTE = (
    "bl 2.27.1 没有本地持久对话 agent（没有 bl agent/run 这种常驻会话）。"
    "text chat 是单次模型调用，没有服务端 session id。"
    "flow-agent call --session-id 与 managed-agent session send 需要已经存在的应用或 agents.yaml，桥不创建、不猜测这些 id。"
    "自然语言派发走 bl text chat；reply 把桥保存的上文重新放进同一次请求，conversation=simulated。"
    "以 bl 子命令开头的派发会原样执行并返回输出。"
)
BAILIAN_RESOURCES = frozenset("""
auth text embedding rerank batch omni image video vision decision parsex config
update app flow-agent memory knowledge mcp connector search speech file console
agents benefit usage billing pipeline advisor doctor model cmodel workspace quota
monitor log alert permission dataset eval finetune deploy token-plan ticket plugin
skill managed-agent sandbox
""".split())
BAILIAN_BLOCKED = (
    ("auth", "login"),
    ("auth", "logout"),
    ("auth", "generate-access-token"),
    ("config", "set"),
    ("managed-agent", "destroy"),
    ("managed-agent", "vault", "credential"),
)

def canonical_agent(name):
    n = (name or "codex").strip().lower()
    return AGENT_ALIASES.get(n, n)

def agent_exe(name):
    name = canonical_agent(name)
    for cand in AGENT_BINS.get(name, (name,)):
        exe = shutil.which(cand)
        if exe:
            return exe
    for p in AGENT_FALLBACK_PATHS.get(name, []):
        try:
            if p.exists() and os.access(p, os.X_OK):
                return str(p)
        except Exception:
            pass
    return None

def doubao_work_client_path():
    for p in DOUBAO_WORK_CLIENT_PATHS:
        if p.exists():
            return str(p)
    return None

def app_bundle_version(app_path):
    if not app_path:
        return None
    try:
        with open(Path(app_path) / "Contents" / "Info.plist", "rb") as f:
            d = plistlib.load(f)
        return d.get("CFBundleShortVersionString")
    except Exception:
        return None

def doubao_work_ark_path():
    here = Path(__file__).resolve().parent / "doubao_work_ark.py"
    if here.is_file():
        return str(here)
    alt = HOME / "app" / "doubao_work_ark.py"
    if alt.is_file():
        return str(alt)
    return None

def doubao_work_ark_key():
    """Read the Ark API key without logging or exposing it. Empty string if absent."""
    v = os.environ.get("ARK_API_KEY", "").strip()
    if v:
        return v
    f = Path.home() / ".muse" / "ark.env"
    try:
        for line in f.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("ARK_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""

def redact_secrets(s):
    s = str(s or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", s)
    s = re.sub(r"\b(AIza[0-9A-Za-z_\-]{8,}|sk-[A-Za-z0-9_\-]{8,}|xai-[A-Za-z0-9_\-]{8,}|gh[opsu]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b", "<redacted>", s)
    s = re.sub(r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|secret|authorization)(['\"\s:=]+)[^'\"\s,}]+", r"\1\2<redacted>", s)
    s = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<redacted-email>", s)
    return s

def normalize_usage(u):
    if not isinstance(u, dict):
        return u
    out = dict(u)
    if "input_tokens" not in out:
        if "inputTokens" in out:
            out["input_tokens"] = out["inputTokens"]
        elif isinstance(out.get("input"), (int, float)):
            out["input_tokens"] = out["input"]
    if "output_tokens" not in out:
        if "outputTokens" in out:
            out["output_tokens"] = out["outputTokens"]
        elif isinstance(out.get("output"), (int, float)):
            out["output_tokens"] = out["output"]
    if "input_tokens" not in out and isinstance(out.get("prompt_tokens"), (int, float)):
        out["input_tokens"] = out["prompt_tokens"]
    if "output_tokens" not in out and isinstance(out.get("completion_tokens"), (int, float)):
        out["output_tokens"] = out["completion_tokens"]
    if "total_tokens" not in out and isinstance(out.get("total"), (int, float)):
        out["total_tokens"] = out["total"]
    return out

def load_gemini_env(env):
    """Gemini CLI reads GEMINI_API_KEY from the environment (its ~/.gemini/.env is not
    auto-loaded by every invocation). Load only known keys from the existing file;
    values are never logged or stored."""
    f = Path.home() / ".gemini" / ".env"
    if not f.is_file():
        return env
    allowed = {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL",
               "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"}
    try:
        for line in f.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in allowed and k not in env and v:
                env[k] = v
    except Exception:
        pass
    return env

def agent_env(t):
    env = dict(os.environ)
    agent = canonical_agent(t.get("agent") or "codex")
    if agent == "dsh" and (HOME / "dsh-key").exists():
        env["DEEPSEEK_API_KEY"] = (HOME / "dsh-key").read_text().strip()
    if agent == "gemini":
        env = load_gemini_env(env)
    if agent == "bailian":
        # DashScope is reached directly. Do not inherit a local proxy meant for other CLIs.
        for k in list(env):
            if k.lower() in ("http_proxy", "https_proxy", "all_proxy"):
                env.pop(k, None)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    return env

def devin_resolved_model(t):
    requested = (t.get("model") or "").strip()
    if requested:
        return requested
    return (os.environ.get("DEVIN_MODEL") or DEVIN_DEFAULT_MODEL).strip()

def devin_permission_mode(sandbox):
    # Bridge default sandbox is "full". That maps to Devin's dangerous mode,
    # the same full-permission convention used for the other agents.
    if sandbox == "full":
        return "dangerous"
    if sandbox == "workspace-write":
        return "accept-edits"
    return "normal"

def _cleanup_devin_prompt(t):
    if not isinstance(t, dict):
        return
    for key in ("_devin_prompt_file", "_bailian_prompt_file", "_doubao_work_prompt_file"):
        p = t.pop(key, None)
        if not p:
            continue
        try:
            Path(p).unlink()
        except Exception:
            pass

def _devin_db():
    if not DEVIN_DB.exists():
        return None
    try:
        return sqlite3.connect(f"file:{DEVIN_DB}?mode=ro", uri=True, timeout=2)
    except Exception:
        return None

def devin_session_ids():
    con = _devin_db()
    if not con:
        return set()
    try:
        return {row[0] for row in con.execute("select id from sessions") if row[0]}
    except Exception:
        return set()
    finally:
        con.close()

_DEVIN_TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens", "inputTokens",
                     "outputTokens", "totalTokens", "thoughtTokens", "cachedReadTokens",
                     "cachedWriteTokens", "cache_read_input_tokens", "cache_creation_input_tokens")

def _collect_token_fields(obj, sink):
    if isinstance(obj, dict):
        if any(k in obj for k in _DEVIN_TOKEN_KEYS):
            for k in _DEVIN_TOKEN_KEYS:
                if isinstance(obj.get(k), (int, float)):
                    sink[k] = obj[k]
        for v in obj.values():
            _collect_token_fields(v, sink)
    elif isinstance(obj, list):
        for v in obj:
            _collect_token_fields(v, sink)

def devin_session_token_usage(session_id):
    """Last numeric token fields found in session metadata. None if the store has none."""
    if not session_id:
        return None
    con = _devin_db()
    if not con:
        return None
    try:
        rows = con.execute(
            "select metadata from message_nodes where session_id=? order by node_id",
            (session_id,)).fetchall()
    except Exception:
        return None
    finally:
        con.close()
    found = {}
    for (meta,) in rows:
        if not meta:
            continue
        try:
            obj = json.loads(meta)
        except Exception:
            continue
        _collect_token_fields(obj, found)
    if not found:
        return None
    return normalize_usage(found)

def devin_list_in(cwd):
    exe = agent_exe("devin")
    if not exe or not cwd:
        return []
    try:
        r = subprocess.run([exe, "list", "--format", "json", "--process-model", "in-process"],
                           capture_output=True, text=True, timeout=25, cwd=cwd)
    except Exception:
        return []
    text = (r.stdout or "").strip()
    if not text:
        return []
    data = None
    try:
        data = json.loads(text)
    except Exception:
        i, j = text.find("["), text.rfind("]")
        if i >= 0 and j > i:
            try:
                data = json.loads(text[i:j + 1])
            except Exception:
                return []
    if isinstance(data, dict):
        data = data.get("sessions") or data.get("items") or []
    return data if isinstance(data, list) else []

def devin_pick_session(cwd, before_ids, resume_id=None):
    if resume_id:
        return resume_id
    before_ids = set(before_ids or [])
    cwd_res = None
    try:
        cwd_res = str(Path(cwd).expanduser().resolve()) if cwd else None
    except Exception:
        cwd_res = cwd
    best, best_ts = None, -1
    con = _devin_db()
    if con:
        try:
            rows = con.execute(
                "select id, working_directory, last_activity_at from sessions").fetchall()
            for sid, wd, ts in rows:
                if not sid or sid in before_ids:
                    continue
                if cwd_res and wd:
                    try:
                        same = str(Path(wd).expanduser().resolve()) == cwd_res
                    except Exception:
                        same = wd == cwd
                    if not same:
                        continue
                ts = ts or 0
                if ts >= best_ts:
                    best, best_ts = sid, ts
        except Exception:
            pass
        finally:
            con.close()
    if best:
        return best
    for it in devin_list_in(cwd):
        if not isinstance(it, dict):
            continue
        sid = it.get("id") or it.get("session_id") or it.get("sessionId")
        if sid and sid not in before_ids:
            return sid
    return None

def devin_auth_summary():
    """Login/plan only. Never return the raw `devin auth status` text (it contains account identifiers)."""
    exe = agent_exe("devin")
    if not exe:
        return {"logged_in": False, "auth": "devin not found"}
    r = _run([exe, "auth", "status"], timeout=20)
    text = ((r.get("out") or "") + "\n" + (r.get("err") or ""))
    low = text.lower()
    logged = ("logged in" in low) and ("not logged" not in low) and ("logged out" not in low)
    plan = tier = None
    for line in text.splitlines():
        s = line.strip()
        key, _, val = s.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key == "plan" and val:
            plan = val[:80]
        elif key == "tier" and val:
            tier = val[:80]
    if logged:
        auth = "Logged in (via Devin)"
    elif r.get("rc") not in (0, None) and not text.strip():
        auth = "auth status failed"
    else:
        auth = "not logged in"
    return {"logged_in": logged, "auth": auth, "plan": plan, "tier": tier}

def memory_brief(agent):
    """USER.md excerpt plus the newest handoff. Never reads outside the shared library."""
    mem = MEMORY_ROOT
    if not mem.is_dir():
        return ""
    parts = []
    header = (
        "【共享记忆自动注入（桥）】来源 ~/Projects/agent-memory/ 。"
        "开工先读最新 handoff、USER.md、对应项目页、decisions.md 与 agents/%s.md。"
        "禁止写入 token、密码、API key、服务器细节或私人聊天；不碰 ~/.ssh 和凭据目录；不 push 共享库。"
        "任务结束后桥会写回 log、projects/agent-bridge.md 和 handoff/%s-latest.md，并在共享库做本地 commit。"
        "用户任务如果明确要求改某个项目，再改那个项目并更新它的项目页。"
    ) % (agent, agent)
    parts.append(header)
    hdir = mem / "handoff"
    latest = None
    if hdir.is_dir():
        try:
            cands = [p for p in hdir.glob("*-latest.md")
                     if p.is_file() and not p.name.startswith("example")
                     and not p.name.startswith(agent + "-")]
            cands.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            if cands:
                latest = cands[0]
        except Exception:
            latest = None
    if latest:
        try:
            txt = latest.read_text(errors="replace")[:900].strip()
            if txt:
                parts.append("【最新 handoff：%s】\n%s" % (latest.name, txt))
        except Exception:
            pass
    try:
        user = (mem / "USER.md").read_text(errors="replace")[:900].strip()
        if user:
            parts.append("【USER.md 摘要】\n" + user)
    except Exception:
        pass
    return "\n\n".join(parts)

def _bailian_blocked(args):
    for blocked in BAILIAN_BLOCKED:
        if tuple(args[:len(blocked)]) == blocked:
            return "bridge refuses this bl command (%s)" % " ".join(blocked)
    for a in args:
        low = a.lower()
        if low in ("--api-key", "--verbose") or low.startswith("--api-key=") or low.startswith("--verbose="):
            return "bridge refuses a bl flag that would expose credentials"
    return None

def bailian_classify(prompt):
    """Return ('chat', None), ('cmd', argv), or ('error', message)."""
    text = (prompt or "").strip()
    forced = False
    if text == "bl" or text.startswith("bl "):
        forced = True
        text = text[3:].strip()
        if not text:
            return "error", "empty bl command"
    try:
        args = shlex.split(text, posix=True)
    except ValueError:
        if forced:
            return "error", "could not parse bl command"
        return "chat", None
    if not args:
        if forced:
            return "error", "empty bl command"
        return "chat", None
    if not forced and args[0] not in BAILIAN_RESOURCES:
        return "chat", None
    if args[0].startswith("-") or "/" in args[0] or args[0] in (".", ".."):
        return "error", "bl command must start with a resource name"
    err = _bailian_blocked(args)
    if err:
        return "error", err
    return "cmd", args

def bailian_final_text(obj):
    if isinstance(obj, str) and obj.strip():
        return obj.strip()
    if isinstance(obj, list):
        parts = [bailian_final_text(x) for x in obj]
        parts = [p for p in parts if p]
        return "\n".join(parts) if parts else None
    if not isinstance(obj, dict):
        return None
    content = obj.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        msg = (choices[0] or {}).get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str) and msg["content"].strip():
            return msg["content"].strip()
    output = obj.get("output")
    if isinstance(output, dict):
        for k in ("text", "content", "message"):
            if isinstance(output.get(k), str) and output[k].strip():
                return output[k].strip()
        got = bailian_final_text(output)
        if got:
            return got
    for k in ("text", "result", "message", "answer"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return deep_final_text(obj)

def bailian_turns(session_id, skip_id=None, agent="bailian"):
    if not session_id:
        return []
    with LOCK:
        items = []
        for t in TASKS.values():
            if canonical_agent(t.get("agent")) != canonical_agent(agent):
                continue
            if skip_id and t.get("id") == skip_id:
                continue
            sid = t.get("thread_id") or t.get("resume_thread") or t.get("new_session_id")
            if sid != session_id:
                continue
            if t.get("status") not in ("done", "failed", "timeout", "cancelled"):
                continue
            items.append(dict(t))
    items.sort(key=lambda t: t.get("created_at") or "")
    return items

def _bailian_env_no_proxy():
    return agent_env({"agent": "bailian"})

def bailian_auth_summary():
    """Boolean only. Never return the raw auth payload (it can carry account identifiers)."""
    exe = agent_exe("bailian")
    if not exe:
        return {"logged_in": False, "auth": "bl not found"}
    try:
        r = subprocess.run([exe, "auth", "status", "--output", "json", "--quiet"],
                           capture_output=True, text=True, timeout=25, env=_bailian_env_no_proxy())
    except Exception:
        return {"logged_in": False, "auth": "auth status failed"}
    blob = (r.stdout or "") + "\n" + (r.stderr or "")
    i, j = blob.find("{"), blob.rfind("}")
    authed = None
    if i >= 0 and j > i:
        try:
            data = json.loads(blob[i:j + 1])
            if isinstance(data, dict) and isinstance(data.get("authenticated"), bool):
                authed = data["authenticated"]
        except Exception:
            authed = None
    if authed is None:
        authed = r.returncode == 0 and '"authenticated": true' in blob.replace(" ", "")
    return {"logged_in": bool(authed),
            "auth": "authenticated" if authed else "not authenticated"}

def _json_object(text):
    blob = text or ""
    i, j = blob.find("{"), blob.rfind("}")
    if i < 0 or j <= i:
        i, j = blob.find("["), blob.rfind("]")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(blob[i:j + 1])
    except Exception:
        return None

def _redact_obj(obj, depth=0):
    if depth > 5:
        return "<depth>"
    if isinstance(obj, dict):
        out = {}
        for k, v in list(obj.items())[:40]:
            if re.search(r"(?i)token|secret|password|api[_-]?key|authorization|cookie|credential", str(k)):
                out[k] = "<redacted>"
            else:
                out[k] = _redact_obj(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_obj(v, depth + 1) for v in obj[:20]]
    if isinstance(obj, str):
        return redact_secrets(obj)[:500]
    return obj

_BAILIAN_USAGE_CACHE = {"t": 0, "data": None}

def bailian_usage():
    now_ts = time.time()
    if _BAILIAN_USAGE_CACHE["data"] is not None and now_ts - _BAILIAN_USAGE_CACHE["t"] < 600:
        return _BAILIAN_USAGE_CACHE["data"]
    exe = agent_exe("bailian")
    info = {
        "source": "bl auth status (authenticated only) + bl benefit free-tier when the command succeeds",
        "conversation": "simulated",
        "note": BAILIAN_SESSION_NOTE,
        "chat_model_default": BAILIAN_CHAT_MODEL,
    }
    if not exe:
        info["quota"] = {"available": False, "reason": "bl not found"}
        return info
    auth = bailian_auth_summary()
    info["logged_in"] = auth.get("logged_in")
    info["auth"] = auth.get("auth")
    try:
        r = subprocess.run([exe, "benefit", "free-tier", "--output", "json", "--quiet"],
                           capture_output=True, text=True, timeout=30, env=_bailian_env_no_proxy())
    except Exception as e:
        info["quota"] = {"available": False, "reason": redact_secrets(str(e))[:300]}
        _BAILIAN_USAGE_CACHE.update(t=now_ts, data=info)
        return info
    obj = _json_object((r.stdout or "") + "\n" + (r.stderr or ""))
    if r.returncode != 0 or obj is None:
        err = redact_secrets(((r.stderr or "") + "\n" + (r.stdout or "")).strip())[:400]
        info["quota"] = {"available": False,
                         "reason": err or "bl benefit free-tier returned no parseable quota; remaining credit is not guessed"}
    else:
        info["quota"] = {"available": True, "free_tier": _redact_obj(obj)}
    _BAILIAN_USAGE_CACHE.update(t=now_ts, data=info)
    return info

def _memory_marker(task_id):
    return "<!-- bridge-task:%s -->" % task_id

def memory_writeback(t):
    """Append the shared-library log, project page, and handoff, then commit locally. Never pushes.

    One lock covers every agent: parallel workers must not interleave git add/commit.
    """
    if not isinstance(t, dict):
        return
    with MEMORY_LOCK:
        if t.get("_memory_written"):
            return
        _memory_writeback_body(t)

def _memory_writeback_body(t):
    agent = canonical_agent(t.get("agent") or "")
    if agent not in ("devin", "bailian", "doubao-work"):
        return
    if t.get("status") in (None, "queued", "running"):
        return
    mem = MEMORY_ROOT
    if not mem.is_dir():
        t["memory_writeback"] = {"ok": False, "error": "memory library missing"}
        t["_memory_written"] = True
        return
    t["_memory_written"] = True
    task_id = t.get("id") or "unknown"
    marker = _memory_marker(task_id)
    day = time.strftime("%Y-%m-%d")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    status = t.get("status") or "unknown"
    session = t.get("thread_id") or t.get("resume_thread") or t.get("new_session_id") or ""
    final = redact_secrets(t.get("final") or t.get("error") or "")[:240].replace("\n", " ")
    prompt = redact_secrets(t.get("prompt") or "")[:160].replace("\n", " ")
    conv = t.get("conversation") or ("native" if agent == "devin" else "simulated")
    try:
        log_path = mem / "log" / ("%s.md" % day)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        prev = log_path.read_text(errors="replace") if log_path.exists() else "# %s 工作日志\n" % day
        if marker not in prev:
            entry = (
                "\n- %s 桥写回 %s `%s` status=%s conversation=%s session=%s\n"
                "  - prompt: %s\n  - result: %s\n"
            ) % (marker, stamp, agent, status, conv, session or "-", prompt or "-", final or "-")
            log_path.write_text(prev.rstrip() + "\n" + entry, encoding="utf-8")
        handoff = mem / "handoff" / ("%s-latest.md" % agent)
        handoff.write_text(
            "\n".join([
                "# Handoff: %s" % agent,
                "",
                "- updated: %s" % stamp,
                "- agent: %s" % agent,
                "- 项目: agent-bridge",
                "",
                "## 聊到哪",
                "",
                "桥任务 `%s` 已结束，status=%s，conversation=%s，session=%s。" % (
                    task_id, status, conv, session or "无"),
                "",
                "## 结论",
                "",
                final or "无回复",
                "",
                "## 待办",
                "",
                "无（本条由桥在任务结束时写回）。",
                "",
                "## 上下文要点",
                "",
                "- prompt 摘要：%s" % (prompt or "-"),
                "- 共享库只本地 commit，不 push。凭据不写入。",
                "",
            ]),
            encoding="utf-8",
        )
        page = mem / "projects" / "agent-bridge.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page_txt = page.read_text(errors="replace") if page.exists() else "# agent-bridge\n"
        if marker not in page_txt:
            bullet = "\n- %s %s `%s` status=%s conversation=%s session=%s\n" % (
                marker, stamp, agent, status, conv, session or "-")
            page.write_text(page_txt.rstrip() + "\n" + bullet, encoding="utf-8")
        rels = ["log/%s.md" % day, "handoff/%s-latest.md" % agent, "projects/agent-bridge.md"]
        add = subprocess.run(["git", "-C", str(mem), "add", "--"] + rels,
                             capture_output=True, text=True, timeout=20)
        if add.returncode != 0:
            t["memory_writeback"] = {"ok": False, "error": redact_secrets(add.stderr or add.stdout)[:300]}
            save_task({k: v for k, v in t.items() if k != "proc"})
            return
        msg = "bridge: %s task %s writeback" % (agent, task_id)
        commit = subprocess.run(["git", "-C", str(mem), "commit", "-m", msg, "--"] + rels,
                                capture_output=True, text=True, timeout=30)
        if commit.returncode != 0:
            blob = (commit.stdout or "") + "\n" + (commit.stderr or "")
            if "nothing to commit" in blob or "no changes added" in blob:
                t["memory_writeback"] = {"ok": True, "commit": None, "reason": "no changes"}
                return
            t["memory_writeback"] = {"ok": False, "error": redact_secrets(blob)[:300]}
            save_task({k: v for k, v in t.items() if k != "proc"})
            return
        sha = subprocess.run(["git", "-C", str(mem), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        t["memory_writeback"] = {"ok": True, "commit": (sha.stdout or "").strip(),
                                 "paths": rels, "pushed": False}
        save_task({k: v for k, v in t.items() if k != "proc"})
    except Exception as e:
        t["memory_writeback"] = {"ok": False, "error": redact_secrets(str(e))[:300]}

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
# Every task starts its own thread and CLI process, including several tasks for
# one agent. A reply that continues the same session waits until earlier work
# on that session finishes, so turns stay in order. New tasks do not wait.
SESSION_QUEUES = {}  # resume_thread -> replies not started yet
SESSION_BUSY = {}    # resume_thread -> id of the reply that is running
MEMORY_LOCK = threading.Lock()

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")

def save_task(t):
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TASKS_DIR / (t["id"] + ".json.tmp")
    tmp.write_text(json.dumps(t, ensure_ascii=False, indent=2))
    tmp.replace(TASKS_DIR / (t["id"] + ".json"))

def public_task(t, events_tail=30):
    out = {k: v for k, v in t.items() if k not in ("proc", "events") and not str(k).startswith("_")}
    # events_tail=0 must mean no events: [-0:] would return the whole list,
    # which made /status an 85MB response and hung the remote-control space.
    out["events"] = t.get("events", [])[-events_tail:] if events_tail else []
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
    agent = canonical_agent(t.get("agent") or "codex")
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
    if agent == "grok":
        exe = agent_exe("grok")
        if not exe: return None, "grok not found in PATH"
        cmd = [exe, "--output-format", "json"]
        if t["sandbox"] == "full":
            cmd += ["--always-approve"]
        elif t["sandbox"] == "workspace-write":
            cmd += ["--permission-mode", "acceptEdits"]
        else:
            cmd += ["--permission-mode", "plan"]
        if t.get("model"): cmd += ["-m", t["model"]]
        if t.get("resume_thread"):
            cmd += ["-r", t["resume_thread"]]
        elif t.get("new_session_id"):
            cmd += ["-s", t["new_session_id"]]
        # No prompt value after -p => grok reads the prompt from stdin.
        return cmd + ["-p"], None
    if agent == "gemini":
        exe = agent_exe("gemini")
        if not exe: return None, "gemini not found in PATH"
        mode = "plan" if t["sandbox"] == "read-only" else (
            "auto_edit" if t["sandbox"] == "workspace-write" else "yolo")
        cmd = [exe, "-p", t["prompt"], "--approval-mode", mode,
               "--output-format", "stream-json", "--skip-trust"]
        if t.get("resume_thread"):
            cmd += ["--resume", t["resume_thread"]]
        elif t.get("new_session_id"):
            cmd += ["--session-id", t["new_session_id"]]
        if t.get("model"): cmd += ["-m", t["model"]]
        return cmd, None
    if agent == "antigravity":
        exe = agent_exe("antigravity")
        if not exe: return None, "agy (antigravity) not found in PATH"
        cmd = [exe, "--output-format", "json"]
        if t["sandbox"] == "full":
            cmd += ["--dangerously-skip-permissions"]
        elif t["sandbox"] == "workspace-write":
            cmd += ["--mode", "accept-edits"]
        else:
            cmd += ["--mode", "plan"]
        if t.get("model"): cmd += ["--model", t["model"]]
        if t.get("resume_thread"):
            cmd += ["--conversation", t["resume_thread"]]
        return cmd + ["--print", t["prompt"]], None
    if agent == "claude":
        exe = agent_exe("claude")
        if not exe: return None, "claude (Claude Code CLI) not found in PATH; install/point ~/.local/bin/claude to the CLI"
        mode = "bypassPermissions" if t["sandbox"] == "full" else (
            "acceptEdits" if t["sandbox"] == "workspace-write" else "plan")
        cmd = [exe, "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", mode]
        if t["sandbox"] == "full":
            cmd += ["--dangerously-skip-permissions"]
        if t.get("model"): cmd += ["--model", t["model"]]
        if t.get("resume_thread"):
            cmd += ["--resume", t["resume_thread"]]
        elif t.get("new_session_id"):
            cmd += ["--session-id", t["new_session_id"]]
        # Prompt is sent via stdin (no prompt positional); Claude Code reads stdin with -p.
        return cmd, None
    if agent == "devin":
        exe = agent_exe("devin")
        if not exe:
            return None, "devin not found in PATH; expected ~/.local/bin/devin"
        model = devin_resolved_model(t)
        t["model"] = model
        mode = devin_permission_mode(t.get("sandbox") or "full")
        prompt_path = HOME / "prompts" / (t["id"] + ".txt")
        body = t["prompt"]
        brief = memory_brief("devin")
        if brief:
            body = brief + "\n\n【用户任务】\n" + body
            t["memory_injected"] = True
        try:
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(body, encoding="utf-8")
        except Exception as e:
            return None, "failed to write devin prompt file: " + redact_secrets(str(e))[:300]
        t["_devin_prompt_file"] = str(prompt_path)
        # -p is --print. --prompt-file keeps a long prompt out of argv.
        # in-process keeps timeout/cancel on this process group.
        cmd = [exe, "-p", "--prompt-file", str(prompt_path),
               "--permission-mode", mode, "--model", model,
               "--process-model", "in-process", "--verbosity", "0",
               "--respect-workspace-trust", "false"]
        if t.get("resume_thread"):
            cmd += ["--resume", t["resume_thread"]]
        t["conversation"] = "native"
        return cmd, None
    if agent == "bailian":
        exe = agent_exe("bailian")
        if not exe:
            return None, "bl (bailian) not found in PATH; expected ~/.local/npm-global/bin/bl"
        kind, payload = bailian_classify(t.get("prompt") or "")
        if kind == "error":
            return None, payload
        t["session_note"] = BAILIAN_SESSION_NOTE
        if kind == "chat":
            model = (t.get("model") or os.environ.get("BAILIAN_CHAT_MODEL") or BAILIAN_CHAT_MODEL).strip()
            t["model"] = model
            messages = [{
                "role": "system",
                "content": "你在回答百炼 text chat 的一次请求。没有服务端会话。"
                           "如果消息里有更早的轮次，那是桥注入的上文，用来模拟续聊。只回答最后一条用户消息。不要输出密钥。",
            }]
            if t.get("resume_thread"):
                t["conversation"] = "simulated"
                for old in bailian_turns(t["resume_thread"], skip_id=t.get("id")):
                    messages.append({"role": "user", "content": (old.get("prompt") or "")[:4000]})
                    messages.append({"role": "assistant",
                                     "content": redact_secrets(old.get("final") or old.get("error") or "")[:4000]})
            else:
                t["conversation"] = "simulated"
            user = t["prompt"]
            brief = memory_brief("bailian")
            if brief:
                user = brief + "\n\n【用户任务】\n" + user
                t["memory_injected"] = True
            messages.append({"role": "user", "content": user})
            msg_path = HOME / "prompts" / (t["id"] + "-messages.json")
            try:
                msg_path.parent.mkdir(parents=True, exist_ok=True)
                msg_path.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
            except Exception as e:
                return None, "failed to write bailian messages file: " + redact_secrets(str(e))[:300]
            t["_bailian_prompt_file"] = str(msg_path)
            cmd = [exe, "text", "chat", "--messages-file", str(msg_path),
                   "--model", model, "--no-stream", "--output", "json", "--quiet",
                   "--enable-search", "false", "--enable-thinking", "false",
                   "--max-tokens", "1024", "--biz-from", "agent-bridge"]
            return cmd, None
        t["conversation"] = "tool"
        t["memory_injected"] = False
        cmd = [exe] + list(payload)
        if "--output" not in cmd and "--output=json" not in cmd and "--output=text" not in cmd:
            cmd += ["--output", "json"]
        if "--quiet" not in cmd:
            cmd += ["--quiet"]
        return cmd, None
    if agent == "doubao-work":
        script = doubao_work_ark_path()
        if not script:
            return None, "doubao_work_ark.py not found next to agent_bridge.py (deploy helper file too)"
        if not doubao_work_ark_key():
            return None, "ARK_API_KEY not configured (set env or ~/.muse/ark.env)"
        model = (t.get("model") or os.environ.get("DOUBAO_WORK_ARK_MODEL") or DOUBAO_WORK_ARK_MODEL).strip()
        t["model"] = model
        t["conversation"] = "simulated"
        t["api_version"] = True
        t["not_client"] = "Volcengine Ark API fallback, not the DoubaoWork desktop client"
        messages = [{"role": "system", "content": DOUBAO_WORK_SYSTEM_PROMPT}]
        if t.get("resume_thread"):
            for old in bailian_turns(t["resume_thread"], skip_id=t.get("id"), agent="doubao-work"):
                messages.append({"role": "user", "content": (old.get("prompt") or "")[:4000]})
                messages.append({"role": "assistant",
                                 "content": redact_secrets(old.get("final") or old.get("error") or "")[:4000]})
        user = t["prompt"]
        brief = memory_brief("doubao-work")
        if brief:
            user = brief + "\n\n【用户任务】\n" + user
            t["memory_injected"] = True
        messages.append({"role": "user", "content": user})
        msg_path = HOME / "prompts" / (t["id"] + "-messages.json")
        try:
            msg_path.parent.mkdir(parents=True, exist_ok=True)
            msg_path.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            return None, "failed to write doubao-work messages file: " + redact_secrets(str(e))[:300]
        t["_doubao_work_prompt_file"] = str(msg_path)
        timeout = max(30, min(int(t.get("timeout_s", 1800)) - 10, 600))
        cmd = [sys.executable, script, "chat", "--messages-file", str(msg_path),
               "--model", model, "--timeout", str(timeout)]
        return cmd, None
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
    agent = canonical_agent(t.get("agent") or "codex")
    t["agent"] = agent
    if t.get("cancelled") or t.get("status") == "cancelled":
        t["status"] = "cancelled"
        t.setdefault("finished_at", now())
        save_task({k: v for k, v in t.items() if k != "proc"})
        return
    if agent == "codex":
        return run_codex_appserver(t)
    if agent == "devin":
        t["_devin_sessions_before"] = sorted(devin_session_ids())
    cmd, err = build_cmd(t)
    if err:
        t.update(status="failed", error=err, finished_at=now())
        _cleanup_devin_prompt(t)
        memory_writeback(t)
        save_task(t); return
    if agent in ("devin", "bailian", "doubao-work"):
        logged = ["<prompt-file>" if str(c).startswith(str(HOME / "prompts")) else c for c in cmd]
        command = " ".join(logged)
    else:
        command = " ".join(cmd[:-1])
    t.update(status="running", started_at=now(), command=command)
    save_task(t)
    try:
        env = agent_env(t)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, cwd=t["cwd"],
                                start_new_session=True, env=env)
    except Exception as e:
        t.update(status="failed", error=str(e), finished_at=now())
        memory_writeback(t)
        save_task(t); return
    t["proc"] = proc
    deadline = time.time() + t.get("timeout_s", 1800)
    stderr_lines = []
    def drain_err():
        for ln in proc.stderr:
            stderr_lines.append(redact_secrets(ln.rstrip())[:500])
    threading.Thread(target=drain_err, daemon=True).start()
    try:
        if agent in ("gemini", "antigravity", "devin", "bailian", "doubao-work"):
            # These CLIs take the prompt as an argument or a prompt file; closing
            # stdin avoids gemini prepending piped stdin and stops devin/bl waiting on it.
            proc.stdin.close()
        else:
            payload = t["prompt"]
            proc.stdin.write(payload); proc.stdin.close()
    except Exception:
        pass
    final = None
    astream = []
    raw_lines = []

    def ingest(ev, record=True):
        nonlocal final
        if not isinstance(ev, dict):
            return
        if record:
            t.setdefault("events", []).append(ev)
        for key in ("thread_id", "session_id", "sessionId", "conversation_id", "conversationId"):
            if isinstance(ev.get(key), str) and ev[key]:
                t["thread_id"] = ev[key]
        sess = ev.get("session") or {}
        if isinstance(sess, dict) and isinstance(sess.get("sessionId"), str) and sess["sessionId"]:
            t["thread_id"] = sess["sessionId"]
        item = ev.get("item") or {}
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            final = item["text"]
        typ = ev.get("type")
        if typ == "result" and isinstance(ev.get("result"), str):
            final = ev["result"]
        if typ == "result":
            if isinstance(ev.get("stats"), dict):
                t["usage"] = normalize_usage(ev["stats"])
            elif isinstance(ev.get("usage"), dict):
                t["usage"] = normalize_usage(ev["usage"])
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                t["cost_usd"] = ev["total_cost_usd"]
            if ev.get("status") == "error":
                e = ev.get("error")
                msg = (e.get("message") if isinstance(e, dict) else e) or "error"
                t["error"] = redact_secrets(str(msg))[:1000]
        if typ == "error" and ev.get("severity") == "error":
            t["error"] = redact_secrets(str(ev.get("message") or "error"))[:1000]
        if typ == "message" and isinstance(ev.get("role"), str):
            content = ev.get("content")
            text = content if isinstance(content, str) else extract_text(content)
            if ev.get("role") == "assistant":
                if ev.get("delta"):
                    astream.append(text or "")
                else:
                    astream[:] = [text or ""]
                final = "".join(astream)
        msg_obj = ev.get("message")
        if isinstance(msg_obj, dict) and msg_obj.get("role") == "assistant":
            content = msg_obj.get("content")
            if isinstance(content, str) and content:
                final = content
            elif isinstance(content, list):
                texts = [c.get("text") for c in content
                         if isinstance(c, dict) and c.get("text")]
                if texts:
                    final = "\n".join(texts)
        fin = ev.get("final") or {}
        if isinstance(fin, dict) and fin.get("text"):
            final = fin["text"]
        if typ in ("final", "text") and isinstance(ev.get("text"), str) and ev.get("text"):
            final = ev["text"]
        if typ == "turn.completed":
            t["usage"] = normalize_usage(ev.get("usage"))
        if not typ:
            # Single JSON object output: grok --output-format json, agy --output-format json.
            if isinstance(ev.get("text"), str) and ev["text"].strip():
                final = ev["text"]
            if isinstance(ev.get("response"), str) and ev["response"].strip():
                final = ev["response"]
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                final = ev["result"]
            if isinstance(ev.get("usage"), dict):
                t["usage"] = normalize_usage(ev["usage"])
            if ev.get("error"):
                e = ev["error"]
                msg = e.get("message") if isinstance(e, dict) else e
                t["error"] = redact_secrets(str(msg))[:1000]
        if agent == "bailian":
            if ev.get("type") == "raw" and str(ev.get("text") or "").strip() in ("{", "}", "[", "]", ","):
                got = None
            else:
                got = bailian_final_text(ev)
            if isinstance(got, str) and got.strip() and got.strip() not in ("{", "}", "[", "]"):
                final = redact_secrets(got)[:8000]
            if isinstance(ev.get("usage"), dict):
                t["usage"] = normalize_usage(ev["usage"])
        if agent == "doubao-work":
            if isinstance(ev.get("usage"), dict):
                t["usage"] = normalize_usage(ev["usage"])
            if isinstance(ev.get("cost_estimate_cny"), (int, float)):
                t["cost_estimate_cny"] = ev["cost_estimate_cny"]
            if isinstance(ev.get("ark_model"), str) and ev["ark_model"]:
                t["ark_model"] = ev["ark_model"]
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                final = redact_secrets(ev["result"])[:8000]
        if agent == "antigravity":
            for k in ("response", "text", "output", "answer"):
                if isinstance(ev.get(k), str) and ev[k].strip():
                    final = ev[k]
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                final = ev["result"]
            if typ in ("assistant", "final", "done"):
                for k in ("content", "message", "text", "response"):
                    if isinstance(ev.get(k), str) and ev[k].strip():
                        final = ev[k]
            if typ in (None, "result", "final", "done"):
                dt = deep_final_text(ev if typ is None else (ev.get("result") or ev))
                if isinstance(dt, str) and dt.strip():
                    final = dt
            if ev.get("error"):
                e = ev["error"]
                msg = e.get("message") if isinstance(e, dict) else e
                t["error"] = redact_secrets(str(msg))[:1000]
    try:
        for line in proc.stdout:
            if time.time() > deadline:
                os.killpg(proc.pid, signal.SIGTERM)
                t["error"] = "timeout"
                break
            line = line.strip()
            if not line:
                continue
            raw_lines.append(line)
            if len(raw_lines) > 5000:
                raw_lines = raw_lines[-5000:]
            try:
                ev = json.loads(line)
            except Exception:
                ev = {"type": "raw", "text": line[:1000]}
            ingest(ev)
            save_task({k: v for k, v in t.items() if k != "proc"})
        proc.wait(timeout=30)
    except Exception as e:
        t["error"] = redact_secrets(str(e))
    if final is None and raw_lines and agent in ("grok", "gemini", "antigravity", "devin", "bailian"):
        buf = "\n".join(raw_lines).strip()
        if buf:
            try:
                obj = json.loads(buf)
                if isinstance(obj, list):
                    for o in obj:
                        ingest(o, record=False)
                else:
                    ingest(obj, record=False)
            except Exception:
                pass
            if final is None and agent == "antigravity":
                for ln in reversed(raw_lines):
                    s = ln.strip()
                    if s and not s.startswith("{") and not s.startswith("}"):
                        final = s[:8000]
                        break
            if final is None and agent == "devin":
                text = "\n".join(ln for ln in raw_lines if ln.strip())
                text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).strip()
                if text:
                    final = text[:8000]
    if agent == "bailian" and raw_lines:
        buf = "\n".join(raw_lines)
        obj = _json_object(buf)
        # Pretty-printed JSON is one object split across lines. A lone "}"
        # must not replace the assistant text inside choices[].message.content.
        if obj is not None:
            got = bailian_final_text(obj)
            if isinstance(got, str) and got.strip() and got.strip() not in ("{", "}", "[", "]"):
                final = redact_secrets(got)[:8000]
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                t["usage"] = normalize_usage(obj["usage"])
        elif not final or str(final).strip() in ("{", "}", "[", "]"):
            text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", buf).strip()
            if text and text not in ("{", "}", "[", "]"):
                final = redact_secrets(text)[:8000]
    rc = proc.returncode
    if t.get("cancelled"):
        t["status"] = "cancelled"
    elif t.get("error") == "timeout":
        t["status"] = "timeout"
    elif rc == 0 and not t.get("error"):
        t["status"] = "done"
    else:
        t["status"] = "failed"
        if not t.get("error"):
            err_txt = "\n".join(stderr_lines[-20:])
            if agent == "devin":
                for ln in stderr_lines:
                    if ln.strip().lower().startswith("error:"):
                        err_txt = ln.strip()
                        break
            t["error"] = err_txt or f"exit code {rc}"
    t.update(exit_code=rc, final=final, finished_at=now(),
             git_changed=git_changed(t["cwd"]))
    if t.get("status") == "done" and not t.get("thread_id") and t.get("new_session_id"):
        t["thread_id"] = t["new_session_id"]
    if agent == "dsh":
        register_dsh_session(t.get("thread_id"))
    if agent == "devin":
        before = t.pop("_devin_sessions_before", None)
        if t.get("resume_thread"):
            if not t.get("thread_id"):
                t["thread_id"] = t["resume_thread"]
        else:
            sid = devin_pick_session(t.get("cwd"), before, None)
            if sid:
                t["thread_id"] = sid
        usage = devin_session_token_usage(t.get("thread_id"))
        if usage and not t.get("usage"):
            t["usage"] = usage
        _cleanup_devin_prompt(t)
    if agent in ("bailian", "doubao-work"):
        if t.get("conversation") == "simulated" or not t.get("thread_id"):
            t["thread_id"] = t.get("resume_thread") or t.get("new_session_id") or t.get("thread_id")
        if t.get("final"):
            t["final"] = redact_secrets(t["final"])[:8000]
        _cleanup_devin_prompt(t)
    t.pop("proc", None)
    memory_writeback(t)
    save_task(t)

def _session_key(t):
    """Replies carry resume_thread. New tasks do not, so they never share a queue."""
    if not isinstance(t, dict):
        return ""
    return str(t.get("resume_thread") or "").strip()

def _start_task_thread(t):
    threading.Thread(target=_run_task_thread, args=(t,), name="bridge-%s" % t["id"], daemon=True).start()

def _run_task_thread(t):
    try:
        if t.get("cancelled") or t.get("status") == "cancelled":
            if t.get("status") != "cancelled":
                t["status"] = "cancelled"
                t.setdefault("finished_at", now())
                save_task({k: v for k, v in t.items() if k != "proc"})
            return
        run_task(t)
    finally:
        _cleanup_devin_prompt(t)
        memory_writeback(t)
        _advance_session(t)

def _advance_session(finished):
    """Start the next reply on this session. Skip replies cancelled while they waited."""
    key = _session_key(finished)
    if not key:
        return
    skipped = []
    nxt = None
    with LOCK:
        if SESSION_BUSY.get(key) != finished.get("id"):
            return
        q = SESSION_QUEUES.get(key) or []
        while q:
            cand = q.pop(0)
            if cand.get("cancelled") or cand.get("status") == "cancelled":
                if cand.get("status") != "cancelled":
                    cand["status"] = "cancelled"
                    cand.setdefault("finished_at", now())
                skipped.append(cand)
                continue
            nxt = cand
            break
        if nxt:
            SESSION_BUSY[key] = nxt["id"]
        else:
            SESSION_BUSY.pop(key, None)
            SESSION_QUEUES.pop(key, None)
    for cand in skipped:
        save_task({k: v for k, v in cand.items() if k != "proc"})
    if nxt:
        _start_task_thread(nxt)

def enqueue_task(t):
    """Start a task immediately. A reply waits only when that same session is already busy."""
    agent = canonical_agent(t.get("agent") or "codex")
    t["agent"] = agent
    key = _session_key(t)
    start_now = False
    with LOCK:
        TASKS[t["id"]] = t
        if key and (SESSION_BUSY.get(key) or SESSION_QUEUES.get(key)):
            SESSION_QUEUES.setdefault(key, []).append(t)
        else:
            if key:
                SESSION_BUSY[key] = t["id"]
            start_now = True
    save_task(t)
    if start_now:
        _start_task_thread(t)

def restore_persisted_tasks():
    """Reload task files. Queued tasks start again. Replies to one session stay in
    created_at order and only the oldest starts now. A running task belonged to a
    process that is gone, so it is marked interrupted."""
    pending = []
    if not TASKS_DIR.is_dir():
        return 0
    for f in TASKS_DIR.glob("*.json"):
        try:
            t = json.loads(f.read_text())
        except Exception:
            continue
        if not isinstance(t, dict) or not t.get("id"):
            continue
        if t.get("status") == "running":
            t["error"] = "bridge restarted while task was running"
            t["status"] = "interrupted"
            save_task(t)
        TASKS[t["id"]] = t
        if t.get("status") == "queued" and not t.get("cancelled"):
            pending.append(t)
    pending.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
    starters = []
    with LOCK:
        for t in pending:
            agent = canonical_agent(t.get("agent") or "codex")
            t["agent"] = agent
            key = _session_key(t)
            if key and (SESSION_BUSY.get(key) or SESSION_QUEUES.get(key)):
                SESSION_QUEUES.setdefault(key, []).append(t)
            else:
                if key:
                    SESSION_BUSY[key] = t["id"]
                starters.append(t)
    for t in starters:
        _start_task_thread(t)
    return len(pending)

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
    "gemini": [Path.home() / ".gemini" / "tmp"],
    "claude": [Path.home() / ".claude" / "projects"],
}
AGY_DB_DIRS = [Path.home() / ".gemini" / "antigravity" / "conversations",
               Path.home() / ".gemini" / "antigravity-cli" / "conversations"]
AGY_SUMMARY_DBS = [Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db",
                   Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"]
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

def deep_final_text(obj, depth=0):
    if depth > 4:
        return None
    if isinstance(obj, str):
        return obj if obj.strip() else None
    if isinstance(obj, dict):
        for k in ("response", "result", "text", "output", "answer", "final", "content", "message"):
            if k not in obj:
                continue
            v = obj[k]
            if isinstance(v, str) and v.strip():
                return v
            if isinstance(v, list):
                t = extract_text(v)
                if t.strip():
                    return t
            if isinstance(v, dict):
                r = deep_final_text(v, depth + 1)
                if r:
                    return r
    if isinstance(obj, list):
        t = extract_text(obj)
        if t.strip():
            return t
    return None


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
        elif ev.get("type") == "gemini":
            role, text = "assistant", extract_text(ev.get("content") or ev.get("text"))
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

def _devin_text_blocks(obj):
    if isinstance(obj, str):
        s = obj.strip()
        if not s:
            return ""
        if s[0] in "[{":
            try:
                return _devin_text_blocks(json.loads(s))
            except Exception:
                return s
        return s
    if isinstance(obj, list):
        parts = []
        for item in obj:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for k in ("text", "content", "message", "body"):
                    if k in item and item[k]:
                        got = _devin_text_blocks(item[k])
                        if got:
                            parts.append(got)
                            break
        return "\n".join(p for p in parts if p).strip()
    if isinstance(obj, dict):
        for k in ("text", "content", "message", "body"):
            if k in obj and obj[k]:
                got = _devin_text_blocks(obj[k])
                if got:
                    return got
    return ""

def _devin_role(value):
    s = str(value or "").strip().lower()
    if s in ("user", "human"):
        return "user"
    if s in ("assistant", "model", "agent"):
        return "assistant"
    return None

def _devin_message(obj):
    if isinstance(obj, str):
        s = obj.strip()
        if s[:1] in "[{":
            try:
                return _devin_message(json.loads(s))
            except Exception:
                return None
        return None
    if isinstance(obj, list):
        msgs = []
        for item in obj:
            got = _devin_message(item)
            if got:
                msgs.extend(got if isinstance(got, list) else [got])
        return msgs or None
    if not isinstance(obj, dict):
        return None
    role = _devin_role(obj.get("role") or obj.get("author") or obj.get("type") or obj.get("kind"))
    text = _devin_text_blocks(obj)
    if role and text:
        return {"role": role, "text": text[:8000]}
    for k in ("message", "chat_message", "payload", "data"):
        if isinstance(obj.get(k), (dict, list, str)):
            got = _devin_message(obj[k])
            if got:
                return got
    return None

def list_devin_sessions(limit=30):
    con = _devin_db()
    items = []
    if con:
        try:
            rows = con.execute(
                "select id, title, working_directory, model, created_at, last_activity_at, hidden "
                "from sessions "
                "order by coalesce(last_activity_at, created_at) desc limit ?",
                (int(limit),)).fetchall()
            for sid, title, cwd, model, created, updated, hidden in rows:
                ts = updated or created or 0
                if ts > 10_000_000_000:
                    ts = int(ts / 1000)
                items.append({"agent": "devin", "session_id": sid,
                              "file": "sessions.db", "mtime": int(ts),
                              "cwd": cwd, "model": model, "hidden": bool(hidden),
                              "preview": (title or "")[:200]})
        except Exception:
            items = []
        finally:
            con.close()
    return items[:limit]

def read_devin_session(session_id):
    con = _devin_db()
    if not con:
        return None
    try:
        row = con.execute("select id from sessions where id=?", (session_id,)).fetchone()
        if not row:
            return None
        nodes = con.execute(
            "select chat_message from message_nodes where session_id=? order by node_id",
            (session_id,)).fetchall()
    except Exception as e:
        return {"agent": "devin", "session_id": session_id, "messages": [],
                "error": redact_secrets(str(e))[:200]}
    finally:
        con.close()
    msgs = []
    unrecognized = 0
    for (raw,) in nodes:
        got = _devin_message(raw)
        if isinstance(got, list):
            msgs.extend(got)
        elif isinstance(got, dict):
            msgs.append(got)
        elif raw and str(raw).strip():
            unrecognized += 1
    out = {"agent": "devin", "session_id": session_id, "messages": msgs[-200:]}
    if unrecognized and not msgs:
        out["note"] = "session exists but chat_message shape was not recognized; messages unavailable, not guessed"
    return out

def list_bailian_sessions(limit=30, agent="bailian"):
    agent = canonical_agent(agent)
    grouped = {}
    with LOCK:
        tasks = [dict(t) for t in TASKS.values() if canonical_agent(t.get("agent")) == agent]
    for t in tasks:
        sid = t.get("thread_id") or t.get("resume_thread") or t.get("new_session_id")
        if not sid:
            continue
        cur = grouped.get(sid)
        if cur is None or (t.get("created_at") or "") >= (cur.get("created_at") or ""):
            grouped[sid] = t
    items = []
    for sid, t in grouped.items():
        items.append({"agent": agent, "session_id": sid,
                      "file": "bridge-tasks", "mtime": t.get("finished_at") or t.get("created_at"),
                      "cwd": t.get("cwd"), "model": t.get("model"),
                      "conversation": t.get("conversation") or "simulated",
                      "preview": redact_secrets(t.get("prompt") or "")[:200]})
    items.sort(key=lambda it: str(it.get("mtime") or ""), reverse=True)
    return items[:limit]

def read_bailian_session(session_id, agent="bailian", note=None):
    agent = canonical_agent(agent)
    turns = bailian_turns(session_id, agent=agent)
    if not turns:
        with LOCK:
            known = any(
                (t.get("thread_id") or t.get("resume_thread") or t.get("new_session_id")) == session_id
                and canonical_agent(t.get("agent")) == agent
                for t in TASKS.values())
        if not known:
            return None
    msgs = []
    for t in turns:
        if t.get("prompt"):
            msgs.append({"role": "user", "text": redact_secrets(t["prompt"])[:8000]})
        if t.get("final"):
            msgs.append({"role": "assistant", "text": redact_secrets(t["final"])[:8000]})
    return {"agent": agent, "session_id": session_id, "messages": msgs[-200:],
            "conversation": "simulated",
            "note": note if note is not None else (BAILIAN_SESSION_NOTE if agent == "bailian" else DOUBAO_WORK_SESSION_NOTE)}

def list_sessions(agent, limit=30):
    if agent == "grok":
        return list_grok_sessions(limit)
    if agent == "antigravity":
        return list_antigravity_sessions(limit)
    if agent == "devin":
        return list_devin_sessions(limit)
    if agent == "bailian":
        return list_bailian_sessions(limit)
    if agent == "doubao-work":
        return list_bailian_sessions(limit, agent="doubao-work")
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
    if agent == "grok":
        return read_grok_session(session_id)
    if agent == "antigravity":
        return read_antigravity_session(session_id)
    if agent == "devin":
        return read_devin_session(session_id)
    if agent == "bailian":
        return read_bailian_session(session_id)
    if agent == "doubao-work":
        return read_bailian_session(session_id, agent="doubao-work", note=DOUBAO_WORK_SESSION_NOTE)
    for f in session_files(agent)[:500]:
        if session_id in f.name:
            sid, msgs = parse_session(agent, f)
            return {"agent": agent, "session_id": sid or session_id, "messages": msgs}
    for f in session_files(agent)[:200]:
        sid, msgs = parse_session(agent, f)
        if sid == session_id:
            return {"agent": agent, "session_id": sid, "messages": msgs}
    return None


# --- Grok sessions (~/.grok/sessions/<encoded-cwd>/<session-id>/{summary.json,updates.jsonl,chat_history.jsonl}) ---
def _grok_session_dirs():
    base = Path.home() / ".grok" / "sessions"
    dirs = []
    if base.is_dir():
        try:
            for summary in base.rglob("summary.json"):
                d = summary.parent
                if "subagents" in d.parts:
                    continue
                dirs.append(d)
        except Exception:
            pass
    def mtime(d):
        best = 0
        for n in ("summary.json", "updates.jsonl", "chat_history.jsonl", "signals.json"):
            f = d / n
            try:
                if f.exists():
                    best = max(best, f.stat().st_mtime)
            except Exception:
                pass
        return best
    return sorted(dirs, key=mtime, reverse=True)

def _grok_extract(ev):
    if not isinstance(ev, dict):
        return None, None, False
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    typ = ev.get("sessionUpdate") or ev.get("type") or payload.get("sessionUpdate") or payload.get("type")
    role = ev.get("role") or payload.get("role")
    chunk = False
    if isinstance(typ, str):
        tl = typ.lower()
        if "thought" in tl:
            return None, None, False
        if "user" in tl and ("message" in tl or "chunk" in tl or "prompt" in tl):
            role, chunk = "user", "chunk" in tl
        elif ("agent" in tl or "assistant" in tl) and ("message" in tl or "chunk" in tl or tl in ("assistant", "assistant_message")):
            role, chunk = "assistant", "chunk" in tl
    if role not in ("user", "assistant"):
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        if msg.get("role") in ("user", "assistant"):
            role = msg["role"]
    if role not in ("user", "assistant"):
        return None, None, False
    content = ev.get("content")
    if content is None:
        content = ev.get("text")
    if content is None:
        content = ev.get("delta")
    if content is None:
        msg = ev.get("message")
        if isinstance(msg, dict):
            content = msg.get("content") or msg.get("text")
        elif isinstance(msg, str):
            content = msg
    if content is None:
        content = payload.get("content") or payload.get("text") or payload.get("message")
    text = content if isinstance(content, str) else extract_text(content)
    if not text or not text.strip():
        return None, None, False
    return role, text.strip(), chunk

def parse_grok_dir(d, max_messages=200):
    data = {}
    sf = d / "summary.json"
    if sf.exists():
        try:
            obj = json.loads(sf.read_text(errors="replace"))
            if isinstance(obj, dict):
                data = obj
        except Exception:
            pass
    sid = data.get("sessionId") or data.get("session_id") or data.get("id") or d.name
    msgs = []
    for fn in ("updates.jsonl", "chat_history.jsonl"):
        f = d / fn
        if not f.exists():
            continue
        try:
            lines = f.read_text(errors="replace").splitlines()
        except Exception:
            continue
        cur = []
        for line in lines:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            role, text, chunk = _grok_extract(ev)
            if not role or not text:
                continue
            if chunk and cur and cur[-1]["role"] == role:
                cur[-1]["text"] = (cur[-1]["text"] + text)[:8000]
            else:
                cur.append({"role": role, "text": text[:8000]})
            if len(cur) > max_messages:
                cur = cur[-max_messages:]
        if cur:
            msgs = cur
            break
    return sid, msgs[-max_messages:], data

def list_grok_sessions(limit=30):
    items = []
    for d in _grok_session_dirs()[:200]:
        sid, msgs, data = parse_grok_dir(d, max_messages=20)
        preview = data.get("title") or data.get("summary") or data.get("preview") or ""
        if not isinstance(preview, str):
            preview = str(preview)
        if not preview:
            preview = next((m["text"] for m in msgs if m["role"] == "user"), "")
        mtime = 0
        for n in ("summary.json", "updates.jsonl", "chat_history.jsonl"):
            f = d / n
            try:
                if f.exists():
                    mtime = max(mtime, int(f.stat().st_mtime))
            except Exception:
                pass
        items.append({"agent": "grok", "session_id": sid, "file": d.name,
                      "mtime": mtime, "preview": preview[:200]})
        if len(items) >= limit:
            break
    return items

def read_grok_session(session_id):
    for d in _grok_session_dirs():
        sid, msgs, data = parse_grok_dir(d, max_messages=200)
        if session_id in (d.name, sid):
            return {"agent": "grok", "session_id": sid, "messages": msgs}
    return None


# --- Antigravity / agy sessions (local conversation sqlite stores) ---
def _iso_to_epoch(s):
    if not s:
        return 0
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0

def list_antigravity_sessions(limit=30):
    seen = {}
    for db in AGY_SUMMARY_DBS:
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = con.execute(
                "select conversation_id, title, preview, step_count, last_modified_time "
                "from conversation_summaries order by last_modified_time desc").fetchall()
            con.close()
        except Exception:
            continue
        for cid, title, preview, steps, lm in rows:
            if not cid:
                continue
            mtime = _iso_to_epoch(lm)
            prev = (title or preview or "")
            item = {"agent": "antigravity", "session_id": cid, "file": f"{cid}.db",
                    "mtime": mtime, "preview": str(prev)[:200], "title": str(title or "")}
            old = seen.get(cid)
            if old:
                if not item["preview"] and old.get("preview"):
                    item["preview"] = old["preview"]
                if not item["title"] and old.get("title"):
                    item["title"] = old["title"]
                if item["mtime"] < old.get("mtime", 0):
                    item["mtime"] = old["mtime"]
            seen[cid] = item
    for d in AGY_DB_DIRS:
        if not d.is_dir():
            continue
        try:
            for f in d.glob("*.db"):
                cid = f.stem
                if cid not in seen:
                    seen[cid] = {"agent": "antigravity", "session_id": cid,
                                 "file": f.name, "mtime": int(f.stat().st_mtime),
                                 "preview": ""}
        except Exception:
            pass
    items = sorted(seen.values(), key=lambda x: x.get("mtime") or 0, reverse=True)
    return items[:limit]

def _pb_strings(buf, path=(), depth=0, out=None):
    """Best-effort protobuf wire walker used to extract message text from agy's
    local conversation sqlite step_payload blobs without depending on its schema."""
    if out is None:
        out = []
    if depth > 5 or not buf:
        return out
    i = 0
    n = len(buf)
    while i < n:
        key = 0; shift = 0; ok = False
        while i < n and shift < 70:
            c = buf[i]; i += 1
            key |= (c & 0x7f) << shift; shift += 7
            if not c & 0x80:
                ok = True; break
        if not ok:
            break
        wt = key & 7; f = key >> 3
        if f == 0:
            break
        if wt == 0:
            while i < n and (buf[i] & 0x80):
                i += 1
            i += 1
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        elif wt == 2:
            ln = 0; shift = 0; ok = False
            while i < n and shift < 70:
                c = buf[i]; i += 1
                ln |= (c & 0x7f) << shift; shift += 7
                if not c & 0x80:
                    ok = True; break
            if not ok or ln < 0 or i + ln > n:
                break
            v = buf[i:i + ln]; i += ln
            try:
                s = v.decode("utf-8")
                printable = sum(1 for ch in s if ch.isprintable() or ch in "\n\r\t")
                if len(s) >= 2 and printable / len(s) > 0.85:
                    out.append((path + (f,), s))
            except Exception:
                pass
            _pb_strings(v, path + (f,), depth + 1, out)
        else:
            break
    return out

def _extract_agy_step_text(payload, step_type):
    if step_type == 14:
        role = "user"
        wanted = [(19, 2)]
    elif step_type == 15:
        role = "assistant"
        wanted = [(20, 1), (20, 8), (20, 2)]
    else:
        return None, None
    strings = _pb_strings(payload)
    cands = []
    for path, text in strings:
        for w in wanted:
            if len(path) >= len(w) and path[-len(w):] == w:
                cands.append(text)
                break
    if not cands:
        for path, text in strings:
            if len(text.strip()) < 2:
                continue
            if path[:1] == (5,):
                continue
            if len(path) >= 2 and path[0] == 19 and path[1] != 2:
                continue
            if text.lstrip().startswith("{"):
                continue
            if "antigravity" in text and "*" in text:
                continue
            cands.append(text)
    if not cands:
        return role, None
    return role, max(cands, key=len).strip()[:8000]

def read_antigravity_session(session_id):
    for d in AGY_DB_DIRS:
        p = d / f"{session_id}.db"
        if not p.exists():
            continue
        msgs = []
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            rows = con.execute("select step_type, step_payload from steps order by idx").fetchall()
            con.close()
            for step_type, payload in rows:
                if not payload:
                    continue
                role, text = _extract_agy_step_text(payload, step_type)
                if role and text:
                    msgs.append({"role": role, "text": text})
        except Exception as e:
            return {"agent": "antigravity", "session_id": session_id, "messages": [],
                    "error": redact_secrets(str(e))[:200]}
        return {"agent": "antigravity", "session_id": session_id, "messages": msgs[-200:]}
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

def grok_usage():
    info = {"source": "grok usage --json (plan) + ~/.grok/sessions/*/signals.json (local)"}
    exe = agent_exe("grok")
    if not exe:
        info.update(available=False, reason="grok not found in PATH")
    else:
        r = _run([exe, "usage", "--json"], timeout=15)
        out = (r.get("out") or "").strip()
        if r.get("rc") == 0 and out:
            try:
                info.update(available=True, plan_usage=json.loads(out))
            except Exception:
                info.update(available=True, raw=redact_secrets(out)[:2000])
        else:
            msg = (r.get("err") or out or "").strip()
            info.update(available=False,
                        reason=redact_secrets(msg)[:1000] or "unknown",
                        note="Grok CLI currently reports plan quota only inside `grok` via /usage; this command returns an error when it cannot show it here.")
    dirs = _grok_session_dirs()
    if dirs:
        d = dirs[0]
        latest = {"session_id": d.name}
        sf = d / "summary.json"
        if sf.exists():
            try:
                obj = json.loads(sf.read_text(errors="replace"))
                if isinstance(obj, dict):
                    for k in ("title", "summary", "model", "model_id", "created_at", "updated_at"):
                        if k in obj:
                            latest[k] = obj[k]
            except Exception:
                pass
        sig = d / "signals.json"
        if sig.exists():
            try:
                obj = json.loads(sig.read_text(errors="replace"))
                if isinstance(obj, dict):
                    latest["signals"] = {k: v for k, v in obj.items()
                                         if any(w in k.lower() for w in ("token", "cost", "usage", "turn"))}
            except Exception:
                pass
        info["latest_session"] = latest
    return info

def gemini_usage():
    auth_type = None
    try:
        st = json.loads((Path.home() / ".gemini" / "settings.json").read_text(errors="replace"))
        auth_type = ((st.get("security") or {}).get("auth") or {}).get("selectedType")
    except Exception:
        pass
    zero = {"input": 0, "output": 0, "cached": 0, "thoughts": 0, "tool": 0, "total": 0}
    total = dict(zero)
    per_model = {}
    sessions = 0
    latest = None
    for f in session_files("gemini")[:100]:
        try:
            lines = f.read_text(errors="replace").splitlines()
        except Exception:
            continue
        sid = None
        found = False
        for line in lines:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            if not sid:
                sid = ev.get("sessionId") or ev.get("session_id")
            if ev.get("type") != "gemini":
                continue
            tok = ev.get("tokens")
            if not isinstance(tok, dict):
                continue
            found = True
            model = ev.get("model") or "unknown"
            pm = per_model.setdefault(model, dict(zero))
            for k in zero:
                v = tok.get(k)
                if isinstance(v, (int, float)):
                    total[k] += int(v)
                    pm[k] += int(v)
            if latest is None:
                latest = {"session_id": sid, "model": model, "tokens": tok, "file": f.name}
        if found:
            sessions += 1
    if auth_type == "gemini-api-key":
        quota = {"available": False,
                 "reason": "Gemini CLI is configured with gemini-api-key (API key billing); there is no subscription quota endpoint. /stats token stats are available locally (local_tokens below)."}
    else:
        quota = {"available": False,
                 "reason": "Account quota is only exposed inside interactive `gemini` via /stats (refreshUserQuota); the bridge reports local /stats-equivalent session token stats and does not issue an extra model request."}
    return {"source": "local Gemini CLI session files (~/.gemini/tmp/*/chats/*.jsonl) + ~/.gemini/settings.json",
            "auth_type": auth_type,
            "quota": quota,
            "local_tokens": {"sessions": sessions, "total": total, "per_model": per_model},
            "latest_session": latest}

def antigravity_usage():
    source = "agy usage --output-format json"
    exe = agent_exe("antigravity")
    if not exe:
        return {"available": False, "reason": "agy not found in PATH", "source": source}
    r = _run([exe, "usage", "--output-format", "json"], timeout=20)
    out = (r.get("out") or "").strip()
    if r.get("rc") == 0 and out:
        try:
            return {"available": True, "quota": json.loads(out), "source": source}
        except Exception:
            return {"available": True, "raw": redact_secrets(out)[:2000], "source": source}
    msg = (r.get("err") or out or "").strip()
    return {"available": False,
            "reason": redact_secrets(msg)[:1000] or f"exit code {r.get('rc')}",
            "source": source,
            "note": "agy reads quota from its signed-in Google account; errors here are returned verbatim (sanitized) rather than guessed."}

def doubao_work_usage():
    client = doubao_work_client_path()
    key_ok = bool(doubao_work_ark_key())
    return {
        "source": "Volcengine Ark chat completions API (API fallback; NOT the DoubaoWork desktop client)",
        "api_version": True,
        "model_default": DOUBAO_WORK_ARK_MODEL,
        "api_key_configured": key_ok,
        "endpoint": DOUBAO_WORK_ARK_URL,
        "conversation": "simulated",
        "client_installed": bool(client),
        "client_path": client,
        "client_version": app_bundle_version(client),
        "client_login": "登录弹窗（飞书一键登录/手机号/扫码）— 当前未登录，客户端 GUI 派活不可用",
        "pricing_cny_per_million_tokens": {
            "input": 0.8, "output": 2.7, "cached_input": 0.16,
            "note": "doubao-seed-2-1-lite 公开列表价，仅量级估算；实际以火山方舟账单为准",
        },
        "quota": {
            "available": False,
            "reason": "火山方舟 API 无免鉴权余额查询接口；桥按任务 usage 统计 token 并估算费用，不猜测余额。",
        },
    }

def claude_usage():
    zero = {"input_tokens": 0, "output_tokens": 0,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    total = dict(zero)
    sessions = 0
    cost = 0.0
    latest = None
    for f in session_files("claude")[:100]:
        found = False
        try:
            lines = f.read_text(errors="replace").splitlines()
        except Exception:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if ev.get("type") == "assistant" and u:
                found = True
                for k in zero:
                    v = u.get(k)
                    if isinstance(v, (int, float)):
                        total[k] += int(v)
                if latest is None:
                    latest = {"session_id": ev.get("sessionId") or f.stem,
                              "model": msg.get("model") or msg.get("id"),
                              "file": f.name, "timestamp": ev.get("timestamp")}
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                cost += float(ev["total_cost_usd"])
        if found:
            sessions += 1
    return {
        "source": "local Claude Code session files (~/.claude/projects/*.jsonl)",
        "quota": {"available": False,
                  "reason": "Claude Code subscription quota is only shown inside interactive `/usage`; non-interactive CLI has no quota endpoint. Local session token stats are reported here; if dispatch says Not logged in, run `claude` then `/login` once."},
        "local_tokens": {"sessions": sessions, "total": total},
        "latest_session": latest,
    }

def devin_usage():
    source = "devin auth status (plan/tier only) + ~/.local/share/devin/cli/sessions.db (local session rows)"
    auth = devin_auth_summary()
    quota = {"available": False,
             "reason": "Devin CLI has no non-interactive quota or usage command (no `devin usage`). "
                       "Plan and tier are read from `devin auth status` when present. "
                       "Remaining credits are unavailable and are not guessed."}
    info = {"source": source, "quota": quota, "auth": auth.get("auth"),
            "logged_in": auth.get("logged_in"), "plan": auth.get("plan"), "tier": auth.get("tier")}
    con = _devin_db()
    if not con:
        info["local_sessions"] = {"available": False, "reason": "sessions.db not found"}
        return info
    try:
        count = con.execute("select count(*) from sessions").fetchone()[0]
        latest = con.execute(
            "select id, model, title, last_activity_at from sessions "
            "order by coalesce(last_activity_at, created_at) desc limit 1").fetchone()
    except Exception as e:
        info["local_sessions"] = {"available": False, "reason": redact_secrets(str(e))[:300]}
        return info
    finally:
        con.close()
    latest_out = None
    tokens = None
    if latest:
        latest_out = {"session_id": latest[0], "model": latest[1], "title": latest[2]}
        tokens = devin_session_token_usage(latest[0])
    info["local_sessions"] = {"available": True, "sessions": count, "latest": latest_out,
                              "latest_tokens": tokens or {"available": False,
                                  "reason": "session metadata has no numeric token fields"}}
    return info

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
    return {"per_agent_via_bridge": per_agent,
            "codex": codex_rate_limits(),
            "grok": grok_usage(),
            "gemini": gemini_usage(),
            "antigravity": antigravity_usage(),
            "doubao-work": doubao_work_usage(),
            "claude": claude_usage(),
            "devin": devin_usage(),
            "bailian": bailian_usage()}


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


# --- Fast screen capture (2026-12-25 remote-control optimisation) ---
# screencapture+sips took ~0.45s/frame; a persistent Quartz helper in the
# bridge venv captures+scales+JPEG-encodes in ~0.04s. Falls back to the old
# path if the helper is unavailable.
_CAPTURE_SRC = r"""
import sys, Quartz
from Foundation import NSMutableData
def cap(tw, q):
    img = Quartz.CGDisplayCreateImage(Quartz.CGMainDisplayID())
    if img is None:
        return b""
    w = Quartz.CGImageGetWidth(img); h = Quartz.CGImageGetHeight(img)
    tw = max(320, min(tw, w)); th = max(1, int(h * tw / w))
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(None, tw, th, 8, tw * 4, cs,
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationLow)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, tw, th), img)
    small = Quartz.CGBitmapContextCreateImage(ctx)
    data = NSMutableData.data()
    dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
    Quartz.CGImageDestinationAddImage(dest, small,
        {Quartz.kCGImageDestinationLossyCompressionQuality: q})
    Quartz.CGImageDestinationFinalize(dest)
    return bytes(data)
out = sys.stdout.buffer
for line in sys.stdin:
    try:
        tw, q = line.split()
        data = cap(int(tw), float(q) / 100.0)
    except Exception:
        data = b""
    out.write(len(data).to_bytes(4, "big")); out.write(data); out.flush()
"""
_CAPTURE_LOCK = threading.Lock()
_CAPTURE_PROC = None
_FRAME_CACHE = {"t": 0.0, "w": 0, "q": 0, "data": b""}
_AGENTS_CACHE = {"t": 0.0, "agents": None}

def _capture_frame(width=960, quality=45):
    global _CAPTURE_PROC
    width = max(480, min(1600, int(width)))
    quality = max(25, min(85, int(quality)))
    with _CAPTURE_LOCK:
        now = time.time()
        c = _FRAME_CACHE
        if c["data"] and c["w"] == width and c["q"] == quality and now - c["t"] < 0.1:
            return c["data"]
        data = b""
        try:
            if _CAPTURE_PROC is None or _CAPTURE_PROC.poll() is not None:
                venv_py = HOME / "venv" / "bin" / "python"
                _CAPTURE_PROC = subprocess.Popen(
                    [str(venv_py), "-c", _CAPTURE_SRC],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            _CAPTURE_PROC.stdin.write(f"{width} {quality}\n".encode())
            _CAPTURE_PROC.stdin.flush()
            hdr = _CAPTURE_PROC.stdout.read(4)
            n = int.from_bytes(hdr, "big") if len(hdr) == 4 else 0
            if 0 < n < 5_000_000:
                data = _CAPTURE_PROC.stdout.read(n)
                if len(data) != n:
                    data = b""
        except Exception:
            try:
                _CAPTURE_PROC.kill()
            except Exception:
                pass
            _CAPTURE_PROC = None
            data = b""
        if not data:
            f = HOME / "screen.jpg"
            _run(["screencapture", "-x", "-t", "jpg", str(f)])
            _run(["sips", "-Z", str(width), "-s", "formatOptions", str(quality), str(f)], timeout=10)
            data = f.read_bytes() if f.exists() else b""
        if data:
            _FRAME_CACHE.update(t=time.time(), w=width, q=quality, data=data)
        return data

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
 while(true){try{const r=await fetch("frame?t="+T+"&w=960&q=45&_="+Date.now());
  if(r.ok){const b=await r.blob();const u=URL.createObjectURL(b);
   img.onload=()=>URL.revokeObjectURL(u);img.src=u;}}catch(e){}
  await new Promise(s=>setTimeout(s,100));}}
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
            qs = _pq(parsed0.query)
            try:
                width = int(qs.get("w", ["960"])[0])
            except Exception:
                width = 960
            try:
                quality = int(qs.get("q", ["45"])[0])
            except Exception:
                quality = 45
            data = _capture_frame(width, quality)
            if not data:
                return self.send_json(500, {"error": "capture failed"})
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
            try:
                while True:
                    data = _capture_frame(960, 45)
                    if data:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                         b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n")
                        self.wfile.write(data)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    time.sleep(0.12)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})
        if self.path == "/status":
            # Agent version probes spawn one subprocess per CLI (~3s); cache 10 min.
            if _AGENTS_CACHE["agents"] is not None and time.time() - _AGENTS_CACHE["t"] < 600:
                agents = _AGENTS_CACHE["agents"]
                with LOCK:
                    recent = sorted(TASKS.values(),
                                    key=lambda t: t.get("created_at") or 0)[-30:]
                    tasks = []
                    for t in recent:
                        pt = public_task(t, 0)
                        for k in ("prompt", "final"):
                            v = pt.get(k)
                            if isinstance(v, str) and len(v) > 2000:
                                pt[k] = v[:2000] + "…[truncated in /status]"
                        tasks.append(pt)
                return self.send_json(200, {"ok": True, "agents": agents,
                                            "roots": [str(r) for r in ROOTS], "tasks": tasks})
            agents = {}
            for name in AGENT_ORDER:
                if name == "doubao-work":
                    script = doubao_work_ark_path()
                    client = doubao_work_client_path()
                    key_ok = bool(doubao_work_ark_key())
                    agents[name] = {
                        "path": script,
                        "version": None,
                        "available": bool(script and key_ok),
                        "mode": "api-fallback",
                        "api_version": True,
                        "not_client": "Volcengine Ark API fallback, NOT the DoubaoWork desktop client",
                        "model": (os.environ.get("DOUBAO_WORK_ARK_MODEL") or DOUBAO_WORK_ARK_MODEL),
                        "endpoint": DOUBAO_WORK_ARK_URL,
                        "api_key_configured": key_ok,
                        "conversation": "simulated",
                        "client_installed": bool(client),
                        "client_path": client,
                        "client_version": app_bundle_version(client),
                        "client_login": "登录弹窗（飞书一键登录/手机号/扫码）— 当前未登录，客户端 GUI 派活不可用",
                        "visibility": AGENT_VISIBILITY.get(name, ""),
                    }
                    continue
                if name == "devin":
                    exe = agent_exe(name)
                    ver = None
                    if exe:
                        try:
                            r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
                            ver = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else None
                        except Exception:
                            pass
                    auth = devin_auth_summary()
                    agents[name] = {"path": exe, "version": ver,
                                    "available": bool(exe),
                                    "logged_in": auth.get("logged_in"),
                                    "auth": auth.get("auth"),
                                    "plan": auth.get("plan"),
                                    "tier": auth.get("tier"),
                                    "visibility": AGENT_VISIBILITY.get(name, "")}
                    continue
                if name == "bailian":
                    exe = agent_exe(name)
                    ver = None
                    if exe:
                        try:
                            r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15,
                                               env=_bailian_env_no_proxy())
                            lines = [ln.strip() for ln in ((r.stdout or "") + "\n" + (r.stderr or "")).splitlines() if ln.strip()]
                            ver = next((ln for ln in lines if ln.lower().startswith("bl ")), lines[0] if lines else None)
                        except Exception:
                            pass
                    auth = bailian_auth_summary()
                    agents[name] = {"path": exe, "version": ver,
                                    "available": bool(exe),
                                    "logged_in": auth.get("logged_in"),
                                    "auth": auth.get("auth"),
                                    "mode": "tool",
                                    "conversation": "simulated",
                                    "chat_model_default": BAILIAN_CHAT_MODEL,
                                    "visibility": AGENT_VISIBILITY.get(name, "")}
                    continue
                exe = agent_exe(name)
                ver = None
                if exe:
                    try:
                        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
                        ver = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else None
                    except Exception:
                        pass
                agents[name] = {"path": exe, "version": ver,
                                "available": bool(exe) or name == "dsh",
                                "visibility": AGENT_VISIBILITY.get(name, "")}
            with LOCK:
                recent = sorted(TASKS.values(),
                                key=lambda t: t.get("created_at") or 0)[-30:]
                tasks = []
                for t in recent:
                    pt = public_task(t, 0)
                    for k in ("prompt", "final"):
                        v = pt.get(k)
                        if isinstance(v, str) and len(v) > 2000:
                            pt[k] = v[:2000] + "…[truncated in /status]"
                    tasks.append(pt)
            _AGENTS_CACHE.update(t=time.time(), agents=agents)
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
            agent = canonical_agent((qs.get("agent") or [""])[0]) if (qs.get("agent") or [""])[0] else ""
            limit = min(int((qs.get("limit") or ["30"])[0] or 30), 100)
            if agent:
                if agent not in AGENTS:
                    return self.send_json(400, {"error": "agent must be one of: " + ", ".join(AGENT_ORDER)})
                return self.send_json(200, {"sessions": list_sessions(agent, limit)})
            return self.send_json(200, {"sessions": sum((list_sessions(a, limit) for a in sorted(AGENTS)), [])})
        if parsed.path.startswith("/sessions/"):
            parts = parsed.path.split("/")
            if len(parts) == 4 and canonical_agent(parts[2]) in AGENTS:
                found = read_session(canonical_agent(parts[2]), unquote(parts[3]))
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
            agent = canonical_agent(data.get("agent") or "codex")
            if agent not in AGENTS:
                return self.send_json(400, {"error": "agent must be one of: " + ", ".join(AGENT_ORDER)})
            if not prompt or len(prompt) > MAX_PROMPT:
                return self.send_json(400, {"error": "prompt required (max 200k chars)"})
            if not cwd:
                return self.send_json(400, {"error": "cwd must be inside an allowed root",
                                            "roots": [str(r) for r in ROOTS]})
            if sandbox not in SANDBOXES:
                return self.send_json(400, {"error": "sandbox must be read-only, workspace-write or full"})
            t = {"id": uuid.uuid4().hex[:12], "status": "queued", "agent": agent, "prompt": prompt,
                 "cwd": cwd, "sandbox": sandbox, "model": data.get("model"),
                 "timeout_s": min(int(data.get("timeout_s") or 1800), 7200),
                 "created_at": now(), "events": []}
            if agent in ("grok", "gemini", "claude", "doubao-work", "bailian"):
                t["new_session_id"] = str(uuid.uuid4())
            enqueue_task(t)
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
                nt = {"id": uuid.uuid4().hex[:12], "status": "queued", "agent": canonical_agent(t.get("agent") or "codex"), "prompt": prompt,
                      "cwd": t["cwd"], "sandbox": t["sandbox"], "model": t.get("model"),
                      "timeout_s": min(int(data.get("timeout_s") or 1800), 7200),
                      "created_at": now(), "events": [],
                      "resume_thread": t["thread_id"], "parent": tid}
                enqueue_task(nt)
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
    # Queued tasks start again. Replies to one session stay ordered. Running
    # tasks cannot be resumed: their CLI process died with the previous bridge.
    restored = restore_persisted_tasks()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"agent-bridge listening on http://127.0.0.1:{args.port}")
    print(f"restored {restored} queued task(s); each task runs concurrently")
    print("allowed roots:", ", ".join(str(r) for r in ROOTS))
    print(f"token file: {TOKEN_FILE}  (copy with: tr -d '\\n' < {TOKEN_FILE} | pbcopy)")
    srv.serve_forever()

if __name__ == "__main__":
    main()
