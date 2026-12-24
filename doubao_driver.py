#!/usr/bin/env python3
"""GUI driver for the Doubao desktop app (豆包 / Doubao 2.app) on macOS.

The consumer Doubao desktop app has no official CLI or public API. This driver
speaks to the app through macOS Accessibility (AXUIElement) + Quartz keyboard
events. It requires the app to already be installed and signed in; it never
touches cookies, credentials or the Keychain.

Commands (stdout is a single JSON object):
  task  --session-id <uuid> | --resume <uuid>   prompt on stdin
  list
  read  --session <id>
  usage
"""
import argparse, base64, json, os, re, subprocess, sys, time, uuid
from pathlib import Path

HOME = Path.home()
BRIDGE_DIR = HOME / ".agent-bridge"
SESSIONS_FILE = BRIDGE_DIR / "doubao_sessions.json"
APP_CANDIDATES = [
    Path("/Applications/Doubao 2.app"),
    Path("/Applications/Doubao.app"),
    Path("/opt/homebrew/Caskroom/doubao"),
]
UI_LABELS = {
    "", "对话", "工作", "项目", "图片生成", "PPT 生成", "帮我写作", "视频生成",
    "更多技能", "快速", "分享链接", "朗读", "对话摘要", "收起侧栏", "设置",
    "工作台", "AI 创作", "定时任务", "插件 · 技能", "资料库", "更多", "最近",
    "新建项目", "创建新项目", "新问答", "搜索", "发送", "停止", "返回顶部",
    "AI 生成可能有误 请核实", "内容由AI生成", "以上内容由AI生成",
    "发消息或按住空格说话...", "发消息或按住空格说话…", "复制", "重新生成",
}
TIME_RE = re.compile(r"^(今天|昨天)\s*\d{1,2}:\d{2}$|^\d{1,2}:\d{2}$")
NOISE_PREFIXES = (
    "已完成思考", "正在搜索", "搜索中", "参考 ", "已参考", "深度思考",
    "思考中", "正在思考", "正在生成", "内容由 AI 生成", "内容由AI生成",
)

try:
    import Quartz
    from AppKit import NSRunningApplication, NSWorkspace, NSApplicationActivateIgnoringOtherApps
except Exception as exc:  # pragma: no cover - environment dependent
    print(json.dumps({"error": "pyobjc Quartz/AppKit unavailable: %s" % exc}, ensure_ascii=False))
    sys.exit(2)

# --- CoreFoundation / ApplicationServices bindings (ctypes, stdlib only) ---
import ctypes
from ctypes import c_void_p, c_char_p, c_long, c_bool, byref

cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
ax = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, ctypes.c_uint32]
cf.CFStringCreateWithCString.restype = c_void_p
cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, ctypes.c_uint32]
cf.CFStringGetCString.restype = c_bool
cf.CFStringGetLength.argtypes = [c_void_p]
cf.CFStringGetLength.restype = c_long
cf.CFGetTypeID.argtypes = [c_void_p]
cf.CFGetTypeID.restype = c_long
cf.CFStringGetTypeID.restype = c_long
cf.CFArrayGetTypeID.restype = c_long
cf.CFArrayGetCount.argtypes = [c_void_p]
cf.CFArrayGetCount.restype = c_long
cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
cf.CFArrayGetValueAtIndex.restype = c_void_p
cf.CFBooleanGetTypeID.restype = c_long
cf.CFBooleanGetValue.argtypes = [c_void_p]
cf.CFBooleanGetValue.restype = c_bool
cf.CFNumberGetTypeID.restype = c_long
cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_int, c_void_p]
cf.CFNumberGetValue.restype = c_bool
cf.CFRelease.argtypes = [c_void_p]
cf.CFRetain.argtypes = [c_void_p]
cf.CFRetain.restype = c_void_p
ax.AXUIElementCreateApplication.argtypes = [ctypes.c_int]
ax.AXUIElementCreateApplication.restype = c_void_p
ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, ctypes.POINTER(c_void_p)]
ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int
ax.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
ax.AXUIElementSetAttributeValue.restype = ctypes.c_int
ax.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
ax.AXUIElementPerformAction.restype = ctypes.c_int
ax.AXValueGetValue.argtypes = [c_void_p, ctypes.c_int, c_void_p]
ax.AXValueGetValue.restype = c_bool

ENC = 0x08000100
_CFS = {}

class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]

def cfstr(s):
    if s not in _CFS:
        _CFS[s] = cf.CFStringCreateWithCString(None, s.encode("utf-8"), ENC)
    return _CFS[s]

def tostr(v):
    if not v:
        return ""
    n = cf.CFStringGetLength(v)
    buf = ctypes.create_string_buffer(n * 4 + 8)
    ok = cf.CFStringGetCString(v, buf, len(buf), ENC)
    return buf.value.decode("utf-8", "replace") if ok else ""

def valstr(v):
    if not v:
        return ""
    tid = cf.CFGetTypeID(v)
    if tid == cf.CFStringGetTypeID():
        return tostr(v)
    if tid == cf.CFBooleanGetTypeID():
        return str(bool(cf.CFBooleanGetValue(v)))
    if tid == cf.CFNumberGetTypeID():
        out = ctypes.c_double()
        cf.CFNumberGetValue(v, 13, byref(out))
        return str(out.value)
    return ""

def attr(el, name):
    v = c_void_p()
    err = ax.AXUIElementCopyAttributeValue(el, cfstr(name), byref(v))
    if err != 0 or not v.value:
        return None
    return v.value

def attr_text(el, name):
    v = attr(el, name)
    if not v:
        return ""
    try:
        return valstr(v)
    finally:
        cf.CFRelease(v)

def attr_frame(el):
    v = attr(el, "AXFrame")
    if not v:
        return None
    try:
        rect = CGRect()
        if not ax.AXValueGetValue(v, 3, byref(rect)):
            return None
        return (rect.origin.x, rect.origin.y, rect.size.width, rect.size.height)
    finally:
        cf.CFRelease(v)

def children(el):
    v = attr(el, "AXChildren")
    if not v:
        return None, []
    tid = cf.CFGetTypeID(v)
    if tid != cf.CFArrayGetTypeID():
        cf.CFRelease(v)
        return None, []
    out = []
    n = cf.CFArrayGetCount(v)
    for i in range(min(n, 300)):
        out.append(cf.CFArrayGetValueAtIndex(v, i))
    return v, out

def app_pid():
    ws = NSWorkspace.sharedWorkspace()
    for a in ws.runningApplications():
        try:
            bid = str(a.bundleIdentifier() or "")
            url = str(a.bundleURL().path() or "") if a.bundleURL() else ""
        except Exception:
            continue
        if bid == "com.bot.pc.doubao" or "Doubao 2.app" in url:
            return int(a.processIdentifier())
    # fallback: window owner named 豆包
    wl = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID)
    for w in wl or []:
        if "豆包" in str(w.get("kCGWindowOwnerName", "")):
            return int(w.get("kCGWindowOwnerPID"))
    return None

def app_path():
    for p in APP_CANDIDATES:
        if p.exists():
            return str(p)
    return None

def launch_app():
    p = app_path()
    if not p:
        return False
    subprocess.run(["open", "-a", p], capture_output=True, timeout=15)
    return True

def activate(pid):
    try:
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app:
            app.unhide()
            app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
            return True
    except Exception:
        pass
    return False

def frontmost_pid():
    try:
        a = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(a.processIdentifier()) if a else None
    except Exception:
        return None

def restore_frontmost(pid):
    if not pid:
        return
    try:
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if a and int(a.processIdentifier()) != app_pid():
            a.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    except Exception:
        pass

def find_web_area(el, depth=0):
    if not el or depth > 14:
        return None
    if attr_text(el, "AXRole") == "AXWebArea":
        return cf.CFRetain(el)
    arr, kids = children(el)
    try:
        for c in kids:
            r = find_web_area(c, depth + 1)
            if r:
                return r
    finally:
        if arr:
            cf.CFRelease(arr)
    return None

def main_window(pid):
    app = ax.AXUIElementCreateApplication(pid)
    v = attr(app, "AXWindows")
    if not v:
        cf.CFRelease(app)
        return None, None
    try:
        tid = cf.CFGetTypeID(v)
        if tid != cf.CFArrayGetTypeID():
            cf.CFRelease(app)
            return None, None
        n = cf.CFArrayGetCount(v)
        for i in range(n):
            w = cf.CFArrayGetValueAtIndex(v, i)
            web = find_web_area(w)
            if web:
                cf.CFRelease(web)
                # keep app + window alive by retaining them for caller's short use
                cf.CFRetain(app)
                cf.CFRetain(w)
                return app, w
    finally:
        cf.CFRelease(v)
    cf.CFRelease(app)
    return None, None

def ensure_ready(timeout=15):
    """Return (pid, app_ref, main_window, error)."""
    pid = app_pid()
    if pid is None:
        launch_app()
        t0 = time.time()
        while time.time() - t0 < timeout:
            pid = app_pid()
            if pid:
                break
            time.sleep(0.4)
    if not pid:
        return None, None, None, "Doubao desktop app not found or not running (install 豆包 / Doubao 2.app)"
    activate(pid)
    opened = False
    t0 = time.time()
    while time.time() - t0 < min(timeout, 12):
        app, win = main_window(pid)
        if win:
            time.sleep(0.3)
            activate(pid)
            return pid, app, win, None
        if not opened:
            launch_app()
            opened = True
        time.sleep(0.5)
    return pid, None, None, "Doubao main window/AXWebArea unavailable (login or window closed?)"

def build_tree(web):
    """Snapshot the AX tree into plain dicts (document order, parent ids)."""
    nodes = []
    def rec(el, parent, depth):
        nid = len(nodes)
        node = {
            "id": nid, "parent": parent, "depth": depth, "children": [],
            "role": attr_text(el, "AXRole"),
            "value": attr_text(el, "AXValue"),
            "title": attr_text(el, "AXTitle"),
            "desc": attr_text(el, "AXDescription"),
            "frame": attr_frame(el),
        }
        nodes.append(node)
        if parent is not None:
            nodes[parent]["children"].append(nid)
        if depth < 35:
            arr, kids = children(el)
            try:
                for k in kids:
                    rec(k, nid, depth + 1)
            finally:
                if arr:
                    cf.CFRelease(arr)
    rec(web, None, 0)
    return nodes

def norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()

def is_noise_text(s):
    s = norm(s)
    if not s or s in UI_LABELS:
        return True
    if TIME_RE.match(s):
        return True
    for p in NOISE_PREFIXES:
        if s.startswith(p):
            return True
    return False

def texts_under(nodes, nid, include_noise=False):
    out = []
    def rec(i):
        n = nodes[i]
        if n["role"] == "AXStaticText":
            v = norm(n["value"])
            if v and (include_noise or not is_noise_text(v)):
                out.append((i, v, n["frame"]))
        for c in n["children"]:
            rec(c)
    rec(nid)
    return out

def ancestors(nodes, nid):
    out = []
    cur = nid
    while cur is not None:
        out.append(cur)
        cur = nodes[cur]["parent"]
    return out

def lca(nodes, a, b):
    sa = set(ancestors(nodes, a))
    cur = b
    while cur is not None:
        if cur in sa:
            return cur
        cur = nodes[cur]["parent"]
    return 0

def child_on_path(nodes, ancestor, nid):
    cur = nid
    while nodes[cur]["parent"] != ancestor:
        cur = nodes[cur]["parent"]
        if cur is None:
            return None
    return cur

def find_prompt_node(nodes, ta_id, prompt):
    np = norm(prompt)
    pref = np[:40] if len(np) > 40 else np
    if not pref:
        return None
    cands = []
    for n in nodes:
        if n["role"] != "AXStaticText":
            continue
        v = norm(n["value"])
        if not v:
            continue
        if pref in v or (len(pref) >= 8 and pref[:8] in v and len(v) <= len(np) + 80):
            l = lca(nodes, ta_id, n["id"])
            cands.append((nodes[l]["depth"], n["id"], l, n["id"]))
    if not cands:
        return None
    # prefer right-aligned user bubbles over assistant echoes / sidebar titles
    wf = nodes[0]["frame"]
    mid_x = (wf[0] + wf[2] * 0.5) if wf else None
    if mid_x is not None:
        right = [c for c in cands if (nodes[c[3]]["frame"] or (0, 0, 0, 0))[0] + (nodes[c[3]]["frame"] or (0, 0, 0, 0))[2] / 2 > mid_x]
        if right:
            cands = right
    # deepest LCA with input, then last occurrence in document order
    cands.sort(key=lambda x: (x[0], x[1]))
    _, _, l, pid = cands[-1]
    return pid, l

def extract_reply(win, prompt):
    web = find_web_area(win)
    if not web:
        return None
    try:
        nodes = build_tree(web)
    finally:
        cf.CFRelease(web)
    ta_id = None
    for n in nodes:
        if n["role"] == "AXTextArea":
            ta_id = n["id"]
            break
    if ta_id is None:
        return None
    found = find_prompt_node(nodes, ta_id, prompt)
    if not found:
        return None
    prompt_id, l = found
    conv_root = child_on_path(nodes, l, prompt_id)
    if conv_root is None:
        return None
    # walk up from prompt node: user turn group is ancestor whose parent has a
    # following sibling turn with non-noise text.
    chain = ancestors(nodes, prompt_id)
    # keep nodes inside conv_root
    chain = [x for x in chain if x == conv_root or conv_root in ancestors(nodes, x)]
    wf = nodes[0]["frame"]
    mid_x = (wf[0] + wf[2] * 0.5) if wf else None
    for u in chain:
        p = nodes[u]["parent"]
        if p is None:
            continue
        # only consider parents inside conv_root
        if not (p == conv_root or conv_root in ancestors(nodes, p)):
            continue
        kids = nodes[p]["children"]
        if u not in kids:
            continue
        for sib in kids[kids.index(u) + 1:]:
            ts = texts_under(nodes, sib)
            if not ts:
                continue
            if mid_x is not None:
                left = [x for x in ts if x[2] and (x[2][0] + x[2][2] / 2) < mid_x]
                if not left:
                    continue
            text = "\n".join(t[1] for t in ts).strip()
            if text:
                return text
    return None

def get_title(win):
    t = norm(attr_text(win, "AXTitle"))
    if t.endswith(" - 豆包"):
        return t[:-len(" - 豆包")].strip()
    if t == "豆包":
        return ""
    return t

def parse_link_title(desc):
    d = norm(desc)
    d = re.sub(r"\s+归档对话\s+更多$", "", d)
    d = re.sub(r"\s+更多$", "", d)
    d = re.sub(r"\s+归档对话$", "", d)
    return d.strip()

def sidebar_links(win):
    web = find_web_area(win)
    if not web:
        return []
    try:
        return _sidebar_links_web(web)
    finally:
        cf.CFRelease(web)

def _sidebar_links_web(web):
    out = []
    def rec(el, depth=0):
        if depth > 28:
            return
        role = attr_text(el, "AXRole")
        if role == "AXLink":
            d = norm(attr_text(el, "AXDescription"))
            t = norm(attr_text(el, "AXTitle"))
            raw = d or t
            if raw and "⇧" not in raw and raw not in UI_LABELS:
                title = parse_link_title(raw)
                if title and title not in UI_LABELS:
                    if title not in out:
                        out.append(title)
            return
        arr, kids = children(el)
        try:
            for c in kids:
                rec(c, depth + 1)
        finally:
            if arr:
                cf.CFRelease(arr)
    rec(web)
    return out

def press_link_by_title(win, title):
    web = find_web_area(win)
    if not web:
        return False
    try:
        return _press_link_web(web, title)
    finally:
        cf.CFRelease(web)

def _press_link_web(web, title):
    found = [False]
    def rec(el, depth=0):
        if depth > 30 or found[0]:
            return
        role = attr_text(el, "AXRole")
        if role == "AXLink":
            raw = norm(attr_text(el, "AXDescription")) or norm(attr_text(el, "AXTitle"))
            if raw and "⇧" not in raw and raw not in UI_LABELS:
                if parse_link_title(raw) == norm(title):
                    err = ax.AXUIElementPerformAction(el, cfstr("AXPress"))
                    if err == 0:
                        found[0] = True
            return
        arr, kids = children(el)
        try:
            for c in kids:
                rec(c, depth + 1)
                if found[0]:
                    break
        finally:
            if arr:
                cf.CFRelease(arr)
    rec(web)
    return found[0]

def find_textarea(win):
    web = find_web_area(win)
    if not web:
        return None
    try:
        return _find_textarea_web(web)
    finally:
        cf.CFRelease(web)

def _find_textarea_web(web):
    found = [None]
    def rec(el, depth=0):
        if depth > 32 or found[0]:
            return
        if attr_text(el, "AXRole") == "AXTextArea":
            found[0] = cf.CFRetain(el)
            return
        arr, kids = children(el)
        try:
            for c in kids:
                rec(c, depth + 1)
                if found[0]:
                    break
        finally:
            if arr:
                cf.CFRelease(arr)
    rec(web)
    return found[0]

def set_textarea(win, text):
    ta = find_textarea(win)
    if not ta:
        return False, "Doubao input box (AXTextArea) not found; app may be on login/error page"
    try:
        err = ax.AXUIElementSetAttributeValue(ta, cfstr("AXValue"), cfstr(text))
    finally:
        cf.CFRelease(ta)
    if err != 0:
        return False, "failed to set Doubao input via AXValue (err %s)" % err
    return True, None

def press_send(win):
    web = find_web_area(win)
    if not web:
        return False
    try:
        return _press_send_web(web)
    finally:
        cf.CFRelease(web)

def _press_send_web(web):
    found = [False]
    def rec(el, depth=0):
        if depth > 32 or found[0]:
            return
        role = attr_text(el, "AXRole")
        if role in ("AXButton", "AXPopUpButton"):
            d = norm(attr_text(el, "AXDescription"))
            t = norm(attr_text(el, "AXTitle"))
            if d == "发送" or t == "发送":
                err = ax.AXUIElementPerformAction(el, cfstr("AXPress"))
                if err == 0:
                    found[0] = True
                return
        arr, kids = children(el)
        try:
            for c in kids:
                rec(c, depth + 1)
                if found[0]:
                    break
        finally:
            if arr:
                cf.CFRelease(arr)
    rec(web)
    return found[0]

def press_new_chat_button(win):
    web = find_web_area(win)
    if not web:
        return False
    try:
        return _press_new_chat_web(web)
    finally:
        cf.CFRelease(web)

def _press_new_chat_web(web):
    found = [False]
    def rec(el, depth=0):
        if depth > 20 or found[0]:
            return
        if attr_text(el, "AXRole") == "AXButton":
            t = norm(attr_text(el, "AXTitle"))
            if t == "新对话 ⇧ ⌘ K":
                if ax.AXUIElementPerformAction(el, cfstr("AXPress")) == 0:
                    found[0] = True
                return
        arr, kids = children(el)
        try:
            for c in kids:
                rec(c, depth + 1)
                if found[0]:
                    break
        finally:
            if arr:
                cf.CFRelease(arr)
    rec(web)
    return found[0]

def has_welcome(win):
    web = find_web_area(win)
    if not web:
        return False
    try:
        nodes = build_tree(web)
    finally:
        cf.CFRelease(web)
    for n in nodes:
        if n["role"] == "AXStaticText" and "有什么我能帮你的吗" in norm(n["value"]):
            return True
    return False

def send_and_wait(pid, win, prompt, timeout, match_prompt=None):
    ok, err = set_textarea(win, prompt)
    if not ok:
        return None, err
    # wait for send button to appear after React input event
    t0 = time.time()
    pressed = False
    while time.time() - t0 < 8:
        time.sleep(0.25)
        if press_send(win):
            pressed = True
            break
    if not pressed:
        # last resort: focus + Enter
        try:
            key(36, [])
            pressed = True
        except Exception:
            pass
    if not pressed:
        return None, "Doubao send button not found"
    sent_at = time.time()
    deadline = sent_at + max(10, timeout)
    last = None
    stable_since = None
    while time.time() < deadline:
        time.sleep(0.35)
        app, w2 = main_window(pid)
        if not w2:
            continue
        try:
            reply = extract_reply(w2, match_prompt or prompt)
        finally:
            cf.CFRelease(w2)
            if app:
                cf.CFRelease(app)
        if reply:
            if reply == last:
                if stable_since and time.time() - stable_since >= 1.6 and time.time() - sent_at >= 1.2:
                    return reply, None
            else:
                last = reply
                stable_since = time.time()
    return None, "timeout waiting for Doubao reply"

def key(keycode, modifiers):
    flags = 0
    for m in modifiers:
        flags |= {"cmd": Quartz.kCGEventFlagMaskCommand,
                  "shift": Quartz.kCGEventFlagMaskShift,
                  "alt": Quartz.kCGEventFlagMaskAlternate,
                  "ctrl": Quartz.kCGEventFlagMaskControl}[m]
    for down in (True, False):
        e = Quartz.CGEventCreateKeyboardEvent(None, int(keycode), down)
        Quartz.CGEventSetFlags(e, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.05)

def new_chat(pid, win):
    for attempt in range(3):
        activate(pid)
        time.sleep(0.4)
        key(40, ["cmd", "shift"])  # ⇧⌘K
        t0 = time.time()
        while time.time() - t0 < 3:
            time.sleep(0.35)
            app, w2 = main_window(pid)
            if not w2:
                continue
            ok = has_welcome(w2) or get_title(w2) in ("", "新对话")
            if ok:
                if app:
                    cf.CFRelease(app)
                return w2
            cf.CFRelease(w2)
            if app:
                cf.CFRelease(app)
        # fallback to sidebar button
        if press_new_chat_button(win):
            time.sleep(1.2)
            app, w2 = main_window(pid)
            if w2:
                if app:
                    cf.CFRelease(app)
                return w2
    return None

def load_map():
    try:
        return json.loads(SESSIONS_FILE.read_text())
    except Exception:
        return {}

def save_map(d):
    try:
        BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SESSIONS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2))
        tmp.replace(SESSIONS_FILE)
    except Exception:
        pass

def b64e(s):
    return "ui-" + base64.urlsafe_b64encode(s.encode("utf-8")).decode().rstrip("=")

def b64d(s):
    s = s[3:]
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace")

def do_task(args, prompt):
    prev = frontmost_pid()
    pid, app, win, err = ensure_ready()
    if err:
        return {"error": err}
    try:
        if args.resume:
            mapping = load_map()
            info = mapping.get(args.resume) or {}
            title = info.get("title")
            if not title:
                return {"error": "Doubao session mapping not found for %s" % args.resume}
            if not press_link_by_title(win, title):
                return {"error": "Doubao conversation not found in sidebar: %s" % title}
            time.sleep(1.2)
            app2, win2 = main_window(pid)
            if win2:
                cf.CFRelease(win)
                if app:
                    cf.CFRelease(app)
                win = win2
                if app2:
                    cf.CFRelease(app2)
            session_id = args.resume
            out_title = title
        else:
            session_id = args.session_id or str(uuid.uuid4())
            nw = new_chat(pid, win)
            if nw:
                if win:
                    cf.CFRelease(win)
                win = nw
            time.sleep(0.4)
            out_title = ""
        match_prompt = prompt.split("【用户任务】\n", 1)[-1] if "【用户任务】\n" in prompt else prompt
        reply, rerr = send_and_wait(pid, win, prompt, args.timeout, match_prompt=match_prompt)
        if rerr:
            return {"error": rerr}
        time.sleep(0.2)
        app2, win2 = main_window(pid)
        if win2:
            out_title = get_title(win2) or out_title
            cf.CFRelease(win2)
            if app2:
                cf.CFRelease(app2)
        else:
            out_title = get_title(win) or out_title
        if not out_title:
            out_title = norm(prompt)[:30]
        mapping = load_map()
        mapping[session_id] = {"title": out_title, "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                               "cwd": args.cwd or ""}
        save_map(mapping)
        return {"text": reply, "session_id": session_id, "session_title": out_title}
    finally:
        for ref in (win, app):
            if ref:
                try:
                    cf.CFRelease(ref)
                except Exception:
                    pass
        restore_frontmost(prev)

def do_list():
    mapping = load_map()
    rev = {v.get("title"): k for k, v in mapping.items() if isinstance(v, dict) and v.get("title")}
    pid = app_pid()
    titles = []
    if pid:
        app, win = main_window(pid)
        if win:
            try:
                titles = sidebar_links(win)
            finally:
                cf.CFRelease(win)
                if app:
                    cf.CFRelease(app)
    if not titles:
        titles = [v.get("title") for v in mapping.values() if isinstance(v, dict) and v.get("title")]
    items = []
    for t in titles:
        sid = rev.get(t)
        if not sid:
            sid = b64e(t)
        items.append({"agent": "doubao", "session_id": sid, "file": "doubao-app",
                      "mtime": 0, "preview": t, "title": t})
    return {"sessions": items}

def find_conv_root(nodes, ta_id, web_id):
    """Find the conversation branch: the nearest ancestor of the input box that
    has a sibling subtree containing real message text (UI toolbar labels are
    filtered out by texts_under)."""
    chain = ancestors(nodes, ta_id)
    chain_set = set(chain)
    for a in chain:
        if a == web_id:
            break
        best = None
        for sib in nodes[a]["children"]:
            if sib in chain_set:
                continue
            ts = texts_under(nodes, sib)
            if ts:
                score = sum(len(x[1]) for x in ts)
                if not best or score > best[0]:
                    best = (score, sib)
        if best and best[0] >= 1:
            return best[1]
    return None

def do_read(session_id):
    mapping = load_map()
    if session_id in mapping:
        title = mapping[session_id].get("title")
    elif session_id.startswith("ui-"):
        title = b64d(session_id)
    else:
        title = session_id
    if not title:
        return {"error": "session not found"}
    prev = frontmost_pid()
    pid = app_pid()
    if not pid:
        return {"error": "Doubao app not running"}
    app, win = main_window(pid)
    if not win:
        return {"error": "Doubao main window unavailable"}
    try:
        activate(pid)
        time.sleep(0.3)
        if not press_link_by_title(win, title):
            return {"error": "Doubao conversation not found in sidebar: %s" % title}
        time.sleep(1.0)
        app2, win2 = main_window(pid)
        if win2:
            cf.CFRelease(win)
            if app:
                cf.CFRelease(app)
            win = win2
            app = app2
        web = find_web_area(win)
        if not web:
            return {"agent": "doubao", "session_id": session_id, "messages": []}
        try:
            nodes = build_tree(web)
        finally:
            cf.CFRelease(web)
        web_id = 0
        ta_id = None
        for n in nodes:
            if n["role"] == "AXTextArea":
                ta_id = n["id"]
        if ta_id is None:
            return {"agent": "doubao", "session_id": session_id, "messages": []}
        conv = find_conv_root(nodes, ta_id, web_id)
        if conv is None:
            return {"agent": "doubao", "session_id": session_id, "messages": []}
        containers = []
        # only walk the conversation subtree
        def walk_conv(i, depth):
            n = nodes[i]
            text_children = [c for c in n["children"] if texts_under(nodes, c)]
            if len(text_children) >= 2:
                containers.append((depth, i))
            for c in n["children"]:
                walk_conv(c, depth + 1)
        walk_conv(conv, 0)
        messages = []
        wf = nodes[web_id]["frame"]
        mid_x = (wf[0] + wf[2] * 0.5) if wf else 0
        if containers:
            containers.sort()
            cont = containers[0][1]
            for c in nodes[cont]["children"]:
                ts = texts_under(nodes, c)
                if not ts:
                    continue
                text = "\n".join(x[1] for x in ts).strip()
                if not text:
                    continue
                role = "assistant"
                fr = next((x[2] for x in ts if x[2]), None)
                if fr and mid_x and (fr[0] + fr[2] / 2) > mid_x:
                    role = "user"
                messages.append({"role": role, "text": text[:8000]})
        else:
            ts = texts_under(nodes, conv)
            if ts:
                messages = [{"role": "user", "text": "\n".join(x[1] for x in ts)[:8000]}]
        if len(messages) == 2 and messages[0]["role"] == "user" and messages[1]["role"] == "user":
            messages[1]["role"] = "assistant"
        return {"agent": "doubao", "session_id": session_id, "messages": messages[-200:]}
    finally:
        for ref in (win, app):
            if ref:
                try:
                    cf.CFRelease(ref)
                except Exception:
                    pass
        restore_frontmost(prev)

def do_usage():
    hints = []
    pid = app_pid()
    if pid:
        app, win = main_window(pid)
        if win:
            try:
                web = find_web_area(win)
                if web:
                    try:
                        nodes = build_tree(web)
                    finally:
                        cf.CFRelease(web)
                    vals = [norm(n["value"]) for n in nodes if n["role"] == "AXStaticText" and norm(n["value"])]
                    for v in vals:
                        if len(v) > 20 or v.startswith(("：", ":")):
                            continue
                        if v in ("免费体验", "今日签到领 200 额度", "额度可用于完成工作任务") or \
                           ("签到" in v and "额度" in v) or "免费体验" in v:
                            if v not in hints:
                                hints.append(v)
            finally:
                cf.CFRelease(win)
                if app:
                    cf.CFRelease(app)
    return {
        "source": "Doubao desktop app UI (豆包 / Doubao 2.app); consumer app has no public usage/quota API",
        "quota": {
            "available": False,
            "reason": "豆包桌面端没有公开的订阅额度/剩余用量查询接口；桥只能读取界面上的提示文字，无法核实真实剩余额度（未知）。",
        },
        "ui_hints": hints[:12],
        "note": "界面文案（如签到领额度/免费体验）仅作参考，不当作精确剩余额度。",
    }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["task", "list", "read", "usage"])
    ap.add_argument("--session-id")
    ap.add_argument("--resume")
    ap.add_argument("--session")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()
    try:
        if args.cmd == "task":
            prompt = sys.stdin.read()
            if not prompt.strip():
                out = {"error": "empty prompt"}
            else:
                out = do_task(args, prompt)
        elif args.cmd == "list":
            out = do_list()
        elif args.cmd == "read":
            out = do_read(args.session or "")
        else:
            out = do_usage()
    except Exception as e:
        out = {"error": "%s: %s" % (type(e).__name__, str(e)[:500])}
    print(json.dumps(out, ensure_ascii=False))

if __name__ == "__main__":
    main()
