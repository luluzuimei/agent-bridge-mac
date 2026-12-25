#!/usr/bin/env python3
"""GUI driver for the DoubaoWork desktop app (豆包工作 / DoubaoWork.app) on macOS.

DoubaoWork (bundle id com.work.pc.doubao, 2.42.17) has no official CLI or public
API. This driver controls the already-running, logged-in desktop app through
macOS Accessibility (AXUIElement) plus Quartz mouse/keyboard events. It never
reads or stores cookies, tokens, credentials or the Keychain.

Commands (stdout is a single JSON object):
  task  --session-id <uuid> | --resume <uuid>   prompt on stdin
  list
  read  --session <id>
  usage
"""
import argparse, base64, fcntl, json, os, re, subprocess, sys, time, uuid
from pathlib import Path

HOME = Path.home()
BRIDGE_DIR = HOME / ".agent-bridge"
SESSIONS_FILE = BRIDGE_DIR / "doubao_work_sessions.json"
LOCK_FILE = BRIDGE_DIR / "doubao_work_driver.lock"
APP_CANDIDATES = [Path("/Applications/DoubaoWork.app")]
APP_BUNDLE_ID = "com.work.pc.doubao"
APP_DOCK_TITLE = "豆包工作"
APP_DISPLAY_NAME = "豆包工作"

UI_LABELS = {
    "", "工作台", "定时任务", "插件 · 技能", "资料库", "更多", "最近", "项目",
    "新建项目", "创建新项目", "对话列表设置", "搜索", "设置", "收起侧栏",
    "新工作任务", "新工作任务 ⌘ N", "发送", "停止", "朗读", "复制",
    "重新生成", "分享链接", "对话摘要", "打开标签页", "免费", "免费体验",
    "今日签到领", "200", "额度", "额度可用于完成工作任务", "立即签到",
    "AI 生成可能有误 请核实", "本地运行", "云端运行", "按需确认", "较快",
    "项目", "技能·插件", "更多",
}
TIME_RE = re.compile(r"^(今天|昨天)\s*\d{1,2}:\d{2}$|^\d{1,2}:\d{2}$")
NOISE_PREFIXES = (
    "已完成思考", "正在搜索", "搜索中", "参考 ", "已参考", "深度思考",
    "思考中", "正在思考", "正在生成", "正在工作中", "正在执行", "执行中",
    "内容由 AI 生成", "内容由AI生成", "展开全部",
)
BUSY_MARKERS = ("正在工作中", "正在执行", "正在思考", "思考中", "生成中",
                "停止生成", "停止任务", "停止运行")

try:
    import Quartz
    from AppKit import NSRunningApplication, NSWorkspace, NSApplicationActivateIgnoringOtherApps
    try:
        from AppKit import NSApplicationActivateAllWindows
    except Exception:
        NSApplicationActivateAllWindows = 0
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
    for i in range(min(n, 400)):
        out.append(cf.CFArrayGetValueAtIndex(v, i))
    return v, out

def _running_work_apps():
    out = []
    try:
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            try:
                if str(a.bundleIdentifier() or "") == APP_BUNDLE_ID:
                    out.append(a)
            except Exception:
                continue
    except Exception:
        pass
    return out

def app_pid():
    for a in _running_work_apps():
        try:
            return int(a.processIdentifier())
        except Exception:
            continue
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
    try:
        subprocess.run(["open", "-a", p], capture_output=True, timeout=15)
        return True
    except Exception:
        return False

def frontmost_pid():
    try:
        a = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(a.processIdentifier()) if a else None
    except Exception:
        return None

def ax_windows_count(pid):
    app = ax.AXUIElementCreateApplication(int(pid))
    v = attr(app, "AXWindows")
    try:
        if not v:
            return 0
        if cf.CFGetTypeID(v) != cf.CFArrayGetTypeID():
            return 0
        return int(cf.CFArrayGetCount(v))
    finally:
        if v:
            cf.CFRelease(v)
        cf.CFRelease(app)

def dock_press(title):
    try:
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            try:
                if str(a.bundleIdentifier() or "") != "com.apple.dock":
                    continue
            except Exception:
                continue
            dock_pid = int(a.processIdentifier())
            app = ax.AXUIElementCreateApplication(dock_pid)
            found = [False]
            def rec(el):
                if found[0]:
                    return
                if attr_text(el, "AXRole") == "AXDockItem" and attr_text(el, "AXTitle") == title:
                    err = ax.AXUIElementPerformAction(el, cfstr("AXPress"))
                    found[0] = (err == 0)
                    return
                arr, kids = children(el)
                try:
                    for c in kids:
                        rec(c)
                        if found[0]:
                            return
                finally:
                    if arr:
                        cf.CFRelease(arr)
            rec(app)
            cf.CFRelease(app)
            if found[0]:
                return True
    except Exception:
        pass
    return False

def activate(pid, wait=4.0):
    """Bring DoubaoWork to front. Dock press is the reliable path under Stage Manager."""
    if not pid:
        return False
    if frontmost_pid() == pid and ax_windows_count(pid) > 0:
        return True
    try:
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if a:
            try:
                a.unhide()
            except Exception:
                pass
            opts = NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows
            a.activateWithOptions_(opts)
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < min(1.2, wait):
        if frontmost_pid() == pid and ax_windows_count(pid) > 0:
            return True
        time.sleep(0.2)
    if dock_press(APP_DOCK_TITLE):
        t0 = time.time()
        while time.time() - t0 < max(1.0, wait):
            if frontmost_pid() == pid and ax_windows_count(pid) > 0:
                return True
            time.sleep(0.2)
    return frontmost_pid() == pid and ax_windows_count(pid) > 0

def restore_frontmost(pid):
    if not pid or pid == app_pid():
        return
    try:
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if not a:
            return
        name = str(a.localizedName() or "")
        a.activateWithOptions_(NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows)
        time.sleep(0.25)
        if frontmost_pid() != pid and name:
            dock_press(name)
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
    app = ax.AXUIElementCreateApplication(int(pid))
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
                cf.CFRetain(app)
                cf.CFRetain(w)
                return app, w
    finally:
        cf.CFRelease(v)
    cf.CFRelease(app)
    return None, None

def read_web_nodes(win):
    web = find_web_area(win)
    if not web:
        return None, []
    return web, build_tree(web)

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
        if depth < 40 and len(nodes) < 6000:
            arr, kids = children(el)
            try:
                for k in kids:
                    if len(nodes) >= 6000:
                        break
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

def get_title(win):
    """Return conversation title, or '' for the DoubaoWork home/new-task screen."""
    web = find_web_area(win)
    t = ""
    if web:
        try:
            t = norm(attr_text(web, "AXTitle"))
        finally:
            cf.CFRelease(web)
    if not t:
        t = norm(attr_text(win, "AXTitle"))
    if t.endswith(" - " + APP_DISPLAY_NAME):
        return t[:-len(" - " + APP_DISPLAY_NAME)].strip()
    if t == APP_DISPLAY_NAME:
        return ""
    return t

def page_title(win):
    web = find_web_area(win)
    if web:
        try:
            return norm(attr_text(web, "AXTitle"))
        finally:
            cf.CFRelease(web)
    return norm(attr_text(win, "AXTitle"))

def click(x, y):
    pt = Quartz.CGPointMake(float(x), float(y))
    for typ in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown,
                Quartz.kCGEventLeftMouseUp):
        e = Quartz.CGEventCreateMouseEvent(None, typ, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.08)

def click_node(node):
    f = node.get("frame") if isinstance(node, dict) else None
    if not f or f[2] <= 0 or f[3] <= 0:
        return False
    click(f[0] + f[2] / 2.0, f[1] + f[3] / 2.0)
    return True

def parse_link_title(desc):
    d = norm(desc)
    d = re.sub(r"\s+归档对话\s+更多$", "", d)
    d = re.sub(r"\s+更多$", "", d)
    d = re.sub(r"\s+归档对话$", "", d)
    return d.strip()

def is_conv_link_raw(raw):
    r = norm(raw)
    if not r or "⇧" in r or r in UI_LABELS:
        return False
    return r.endswith("更多") or "归档对话" in r

def sidebar_links_from_nodes(nodes):
    out = []
    for n in nodes:
        if n.get("role") != "AXLink":
            continue
        raw = norm(n.get("desc") or n.get("title") or n.get("value"))
        if not is_conv_link_raw(raw):
            continue
        title = parse_link_title(raw)
        if title and title not in UI_LABELS and title not in out:
            out.append(title)
    return out

def sidebar_links(win):
    web, nodes = read_web_nodes(win)
    if not web:
        return []
    return sidebar_links_from_nodes(nodes)

def press_link_by_title(win, title):
    """Click a sidebar conversation row. AXPress does not navigate DoubaoWork's web UI."""
    target = norm(title)
    web = find_web_area(win)
    if not web:
        return False
    try:
        nodes = build_tree(web)
        for n in nodes:
            if n.get("role") != "AXLink":
                continue
            raw = norm(n.get("desc") or n.get("title") or n.get("value"))
            if not is_conv_link_raw(raw):
                continue
            if parse_link_title(raw) == target:
                return click_node(n)
        return False
    finally:
        cf.CFRelease(web)

def find_textarea_node(nodes):
    cands = []
    for n in nodes:
        if n.get("role") != "AXTextArea":
            continue
        f = n.get("frame")
        if f and (f[2] >= 100) and (f[3] >= 10):
            cands.append(n)
    if not cands:
        return None
    # Prefer the bottom-most wide input box (main composer).
    cands.sort(key=lambda n: (n["frame"][1], -n["frame"][2]))
    return cands[-1]

def find_node_by_button_label(nodes, label, exact=False):
    for n in nodes:
        if n.get("role") not in ("AXButton",):
            continue
        txt = norm(n.get("desc") or n.get("title") or n.get("value"))
        if (txt == label) if exact else (label in txt):
            return n
    return None

def set_textarea_by_node(ta, text):
    # AXUIElement handles are needed; rebuild tree cannot give handles, so caller passes ref.
    err = ax.AXUIElementSetAttributeValue(ta, cfstr("AXValue"), cfstr(text))
    if err != 0:
        return False, "failed to set DoubaoWork input via AXValue (err %s)" % err
    return True, None

def find_textarea_handle(win):
    web = find_web_area(win)
    if not web:
        return None
    try:
        found = [None]
        def rec(el, depth=0):
            if depth > 40 or found[0] is not None or len(found) > 4000:
                return
            if attr_text(el, "AXRole") == "AXTextArea":
                f = attr_frame(el)
                if f and f[2] >= 100 and f[3] >= 10:
                    if found[0] is not None:
                        cf.CFRelease(found[0])
                    found[0] = cf.CFRetain(el)
                return
            arr, kids = children(el)
            try:
                for c in kids:
                    rec(c, depth + 1)
            finally:
                if arr:
                    cf.CFRelease(arr)
        rec(web)
        return found[0]
    finally:
        cf.CFRelease(web)

def set_textarea(win, text):
    ta = find_textarea_handle(win)
    if not ta:
        return False, "DoubaoWork input box (AXTextArea) not found (app may be on login/error page)"
    try:
        return set_textarea_by_node(ta, text)
    finally:
        cf.CFRelease(ta)

def snapshot(pid):
    app, win = main_window(pid)
    if not win:
        if app:
            cf.CFRelease(app)
        return None, None, None, []
    web, nodes = read_web_nodes(win)
    return app, win, nodes, web

def has_input(win):
    ta = find_textarea_handle(win)
    if ta:
        cf.CFRelease(ta)
        return True
    return False

def ensure_ready(timeout=20):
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
        return None, None, None, "DoubaoWork app not found or not running (expected /Applications/DoubaoWork.app)"
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        activate(pid, wait=3.0)
        app, win = main_window(pid)
        if win:
            web, nodes = read_web_nodes(win)
            if web:
                cf.CFRelease(web)
            if len(nodes) > 20 and has_input(win):
                return pid, app, win, None
            last = "DoubaoWork window loaded but input box missing (login screen or loading?)"
            cf.CFRelease(win)
            if app:
                cf.CFRelease(app)
        else:
            last = "DoubaoWork main window unavailable (not frontmost, login or window closed?)"
        time.sleep(0.5)
    return pid, None, None, last or "DoubaoWork ready timeout"

def new_chat(pid, win):
    app, w, nodes, web = snapshot(pid)
    if not w:
        if app:
            cf.CFRelease(app)
        return None
    if web:
        cf.CFRelease(web)
    btn = None
    for n in nodes:
        if n.get("role") == "AXButton" and "新工作任务" in norm(n.get("desc") or n.get("title") or n.get("value")):
            if n.get("frame") and n["frame"][2] >= 100:
                btn = n
                break
    if app:
        cf.CFRelease(app)
    if w and w != win:
        cf.CFRelease(w)
    if not btn:
        return None
    click_node(btn)
    t0 = time.time()
    while time.time() - t0 < 10:
        time.sleep(0.4)
        app2, win2, nodes2, web2 = snapshot(pid)
        if web2:
            cf.CFRelease(web2)
        if not win2:
            if app2:
                cf.CFRelease(app2)
            continue
        ok = get_title(win2) == "" and has_input(win2)
        if ok:
            if win2 == win:
                # same window handle: snapshot added a ref; keep caller's existing ref
                cf.CFRelease(win2)
                if app2:
                    cf.CFRelease(app2)
                return win
            if app2:
                cf.CFRelease(app2)
            return win2
        cf.CFRelease(win2)
        if app2:
            cf.CFRelease(app2)
    return None

def is_busy(nodes):
    for n in nodes:
        if n.get("role") not in ("AXStaticText", "AXButton", "AXHeading"):
            continue
        txt = norm(n.get("value") or n.get("title") or n.get("desc"))
        if not txt or len(txt) > 40:
            continue
        for m in BUSY_MARKERS:
            if m in txt:
                return True
    return False

def _has_ui_ancestor(nodes, idx):
    cur = nodes[idx].get("parent")
    guard = 0
    while cur is not None and guard < 60:
        role = nodes[cur].get("role")
        if role in ("AXButton", "AXPopUpButton", "AXCheckBox", "AXComboBox", "AXTextField", "AXMenu"):
            return True
        cur = nodes[cur].get("parent")
        guard += 1
    return False

def find_doc_editor(nodes):
    for n in nodes:
        if n.get("role") == "AXGroup":
            label = norm(n.get("desc") or n.get("title") or n.get("value"))
            if label == "doc_editor":
                return n["id"]
    return None

def _subtree_texts(nodes, idx, out=None):
    if out is None:
        out = []
    n = nodes[idx]
    if n.get("role") == "AXStaticText":
        txt = norm(n.get("value"))
        if txt and not _has_ui_ancestor(nodes, idx) and not is_noise_text(txt):
            out.append(txt)
    for c in n.get("children", []):
        _subtree_texts(nodes, c, out)
    return out

def _subtree_min_x(nodes, idx):
    """Minimum left edge among descendants (excludes the full-width turn wrapper)."""
    n = nodes[idx]
    best = None
    for c in n.get("children", []):
        cc = nodes[c]
        f = cc.get("frame")
        if f and f[2] > 0 and (best is None or f[0] < best):
            best = f[0]
        x = _subtree_min_x(nodes, c)
        if x is not None and (best is None or x < best):
            best = x
    return best

def _find_turn_container(nodes, root_id):
    """Find the shallowest group whose direct children include >=2 text turns."""
    def walk(i):
        n = nodes[i]
        if n.get("role") == "AXGroup":
            text_kids = [c for c in n.get("children", []) if _subtree_texts(nodes, c)]
            if len(text_kids) >= 2:
                return (i, text_kids)
        for c in n.get("children", []):
            got = walk(c)
            if got:
                return got
        return None
    return walk(root_id)

def _find_first_text_container(nodes, root_id):
    """Fallback for a transcript with only one message block."""
    cand = None
    def walk(i, depth=0):
        nonlocal cand
        n = nodes[i]
        if n.get("role") == "AXGroup":
            kids = [c for c in n.get("children", []) if _subtree_texts(nodes, c)]
            if len(kids) == 1:
                cand = (kids[0], None)
        for c in n.get("children", []):
            walk(c, depth + 1)
    walk(root_id)
    if cand:
        return [cand[0]]
    kids = [c for c in nodes[root_id].get("children", []) if _subtree_texts(nodes, c)]
    return kids

def extract_messages(nodes):
    """Extract user/assistant messages from the conversation DOM snapshot.

    DoubaoWork wraps each turn in a full-width AXGroup. User bubbles are
    right-aligned (left edge well inside the content column); assistant replies
    start near the left edge of the editor. Classifying by the turn container's
    left edge avoids misclassifying inline code/link fragments with zero frames.
    """
    root = find_doc_editor(nodes)
    if root is None:
        return []
    root_frame = nodes[root].get("frame")
    root_x = root_frame[0] if root_frame else 0.0
    found = _find_turn_container(nodes, root)
    blocks = found[1] if found else _find_first_text_container(nodes, root)
    msgs = []
    for b in blocks:
        texts = _subtree_texts(nodes, b)
        if not texts:
            continue
        min_x = _subtree_min_x(nodes, b)
        role = "user" if (min_x is not None and min_x >= root_x + 150) else "assistant"
        text = "\n".join(texts).strip()
        if not text:
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["text"] = (msgs[-1]["text"] + "\n" + text).strip()
        else:
            msgs.append({"role": role, "text": text})
    return msgs

def find_prompt_index(msgs, match_prompt, start_index=0):
    np = norm(match_prompt)
    if not np:
        return None
    pref = np[:28] if len(np) > 28 else np
    for i in range(start_index, len(msgs)):
        m = msgs[i]
        if m.get("role") != "user":
            continue
        txt = norm(m.get("text"))
        if pref and pref in txt:
            return i
        # tolerate UI whitespace/normalization differences for short prompts
        compact_pref = re.sub(r"\s+", "", pref)
        compact_txt = re.sub(r"\s+", "", txt)
        if compact_pref and compact_pref in compact_txt:
            return i
    return None

def collect_reply_after(msgs, user_idx):
    if user_idx is None:
        return ""
    parts = []
    for i in range(user_idx + 1, len(msgs)):
        m = msgs[i]
        if m.get("role") == "user":
            break
        if m.get("role") == "assistant":
            t = m.get("text") or ""
            if t.strip():
                parts.append(t.strip())
    return "\n".join(parts).strip()

def send_and_wait(pid, win, prompt, timeout, match_prompt=None):
    # Snapshot existing messages so replies in a resumed conversation don't leak in.
    app, w, before_nodes, web = snapshot(pid)
    if not w:
        return None, None, "DoubaoWork main window unavailable"
    if web:
        cf.CFRelease(web)
    before_msgs = extract_messages(before_nodes)
    before_count = len(before_msgs)
    ok, err = set_textarea(win, prompt)
    if not ok:
        return None, None, err
    # Wait for send button, then click it (AXPress does not trigger this web UI).
    btn = None
    t0 = time.time()
    while time.time() - t0 < 9:
        time.sleep(0.25)
        app, w2, nodes, web = snapshot(pid)
        if web:
            cf.CFRelease(web)
        if not w2:
            continue
        b = find_node_by_button_label(nodes, "发送", exact=True)
        if b and b.get("frame") and b["frame"][2] > 0:
            btn = b
            break
    if not btn:
        return None, None, "DoubaoWork send button not found"
    click_node(btn)
    sent_at = time.time()
    deadline = sent_at + max(15, timeout)
    mp = match_prompt or prompt
    gist = norm(mp.split("【用户任务】\n", 1)[-1] if "【用户任务】\n" in mp else mp)
    last_reply = None
    stable_since = None
    found_user = None
    while time.time() < deadline:
        time.sleep(0.4)
        app, w2, nodes, web = snapshot(pid)
        if web:
            cf.CFRelease(web)
        if not w2:
            continue
        msgs = extract_messages(nodes)
        if len(msgs) < before_count:
            # page is reloading; don't match stale indexes
            continue
        idx = find_prompt_index(msgs, gist, start_index=max(0, before_count - 1))
        if idx is None:
            # fallback: first new user message after baseline
            for j in range(before_count, len(msgs)):
                if msgs[j].get("role") == "user":
                    idx = j
                    break
        if idx is None:
            continue
        found_user = idx
        reply = collect_reply_after(msgs, idx)
        busy = is_busy(nodes)
        if reply and not busy:
            if reply == last_reply:
                if stable_since and time.time() - stable_since >= 1.6 and time.time() - sent_at >= 1.2:
                    return reply, w2, None
            else:
                last_reply = reply
                stable_since = time.time()
        else:
            last_reply = reply if reply else None
            stable_since = None
        if reply:
            last_reply = reply
    return None, None, "timeout waiting for DoubaoWork reply"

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

def release_snapshot(app, win, web=None):
    if web:
        try: cf.CFRelease(web)
        except Exception: pass
    for ref in (win, app):
        if ref:
            try: cf.CFRelease(ref)
            except Exception: pass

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
                return {"error": "DoubaoWork session mapping not found for %s" % args.resume}
            if not press_link_by_title(win, title):
                return {"error": "DoubaoWork conversation not found in sidebar: %s" % title}
            time.sleep(1.2)
            app2, win2 = main_window(pid)
            if win2:
                if win and win2 != win:
                    cf.CFRelease(win)
                if app and app2 != app:
                    cf.CFRelease(app)
                win, app = win2, app2
            session_id = args.resume
            out_title = title
        else:
            session_id = args.session_id or str(uuid.uuid4())
            nw = new_chat(pid, win)
            if not nw:
                return {"error": "DoubaoWork new task button did not open the home composer"}
            if win and nw != win:
                cf.CFRelease(win)
            win = nw
            app2, win2 = main_window(pid)
            if win2:
                if win and win2 != win:
                    cf.CFRelease(win)
                if app and app2 and app2 != app:
                    cf.CFRelease(app)
                win, app = win2, app2
            time.sleep(0.3)
            out_title = ""
        match_prompt = prompt.split("【用户任务】\n", 1)[-1] if "【用户任务】\n" in prompt else prompt
        reply, win_after, rerr = send_and_wait(pid, win, prompt, args.timeout, match_prompt=match_prompt)
        if rerr:
            return {"error": rerr}
        if win_after and win_after != win:
            cf.CFRelease(win)
            win = win_after
        time.sleep(0.25)
        app2, win2 = main_window(pid)
        if win2:
            out_title = get_title(win2) or out_title
            cf.CFRelease(win2)
            if app2:
                cf.CFRelease(app2)
        else:
            out_title = get_title(win) or out_title
        if not out_title:
            out_title = norm(match_prompt)[:30]
        mapping = load_map()
        mapping[session_id] = {"title": out_title,
                               "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                               "cwd": args.cwd or ""}
        save_map(mapping)
        return {"text": reply, "session_id": session_id,
                "session_title": out_title, "agent": "doubao-work",
                "conversation": "gui"}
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
    rev = {v.get("title"): k for k, v in mapping.items()
           if isinstance(v, dict) and v.get("title")}
    pid = app_pid()
    titles = []
    if pid:
        prev = frontmost_pid()
        try:
            activate(pid, wait=3.0)
            app, win = main_window(pid)
            if win:
                try:
                    titles = sidebar_links(win)
                finally:
                    cf.CFRelease(win)
                    if app:
                        cf.CFRelease(app)
        finally:
            restore_frontmost(prev)
    if not titles:
        titles = [v.get("title") for v in mapping.values()
                  if isinstance(v, dict) and v.get("title")]
    items = []
    for t in titles:
        sid = rev.get(t) or b64e(t)
        items.append({"agent": "doubao-work", "session_id": sid, "file": "doubao-work-app",
                      "mtime": 0, "preview": t, "title": t, "conversation": "gui"})
    return {"sessions": items}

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
        return {"error": "DoubaoWork app not running"}
    app, win = main_window(pid)
    if not win:
        return {"error": "DoubaoWork main window unavailable"}
    try:
        activate(pid, wait=3.0)
        time.sleep(0.3)
        if not press_link_by_title(win, title):
            return {"error": "DoubaoWork conversation not found in sidebar: %s" % title}
        time.sleep(1.0)
        app2, win2 = main_window(pid)
        if win2:
            if win and win2 != win:
                cf.CFRelease(win)
            if app and app2 != app:
                cf.CFRelease(app)
            win, app = win2, app2
        web, nodes = read_web_nodes(win)
        if web:
            cf.CFRelease(web)
        msgs = extract_messages(nodes)
        return {"agent": "doubao-work", "session_id": session_id,
                "messages": msgs[-200:], "conversation": "gui"}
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
    logged_in = None
    pid = app_pid()
    prev = frontmost_pid()
    if pid:
        activate(pid, wait=3.0)
        app, win = main_window(pid)
        if win:
            try:
                logged_in = has_input(win)
                web, nodes = read_web_nodes(win)
                if web:
                    cf.CFRelease(web)
                vals = [norm(n.get("value")) for n in nodes if n.get("role") == "AXStaticText" and norm(n.get("value"))]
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
                restore_frontmost(prev)
    return {
        "source": "DoubaoWork desktop app UI (豆包工作); the app exposes no public usage/quota API",
        "quota": {
            "available": False,
            "reason": "豆包工作桌面端没有公开的订阅额度/剩余用量查询接口；桥只能读取界面上的提示文字，无法核实真实剩余额度（未知）。",
        },
        "ui_hints": hints[:12],
        "logged_in": logged_in,
        "note": "界面文案（如今日签到领额度/免费体验）仅作参考，不当作精确剩余额度。",
    }

def acquire_lock(timeout):
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_FILE, "a+")
    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.time() > deadline:
                f.close()
                raise TimeoutError("another DoubaoWork GUI driver is busy")
            time.sleep(0.5)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["task", "list", "read", "usage"])
    ap.add_argument("--session-id")
    ap.add_argument("--resume")
    ap.add_argument("--session")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()
    lock = None
    try:
        if args.cmd == "task":
            lock = acquire_lock(max(10, args.timeout))
        else:
            lock = acquire_lock(12)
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
    finally:
        if lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass
    print(json.dumps(out, ensure_ascii=False))

if __name__ == "__main__":
    main()
