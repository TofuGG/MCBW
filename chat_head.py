"""
Messenger Chat Bubbles for Windows
- Floating bubble with unread badge + message preview popup
- Frameless pywebview window (hidden/shown, never destroyed)
- Scrollbar hidden via injected CSS
- Resizable with persistent memory
- System tray icon
- Notification grouping, hover preview, click-to-open
"""

import threading
import time
import os
import sys
import ctypes
import ctypes.wintypes
import json
import queue
import tkinter as tk
import atexit
import logging
import io
import webview


def _get_asset_path(filename):
    """Works both for .py and PyInstaller .exe"""
    if getattr(sys, 'frozen', False):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, filename)

# ── Constants ──────────────────────────────────────────────────────────────────
BUBBLE_SIZE      = 58
BUBBLE_COLOR     = "#0084FF"
BUBBLE_HOVER     = "#005FBF"
CHAT_W           = 400
CHAT_H           = 780
SNAP_MARGIN      = 8
TASKBAR_H        = 52
POLL_INTERVAL    = 2.0
DRAG_THRESHOLD   = 8
POPUP_DURATION   = 5000
GROUP_WINDOW     = 10.0
HOVER_DELAY      = 1000
TOAST_DURATION   = 3000
MAX_CHAT_W       = 2400
MAX_CHAT_H       = 1600

# DevTools hotkey watcher (F12 / Ctrl+Shift+I)
VK_F12           = 0x7B
VK_CONTROL       = 0x11
VK_SHIFT         = 0x10
VK_I             = 0x49
DEVTOOLS_POLL_INTERVAL = 0.05
DEVTOOLS_DEBOUNCE      = 1.0

STORAGE_DIR = os.path.join(os.environ.get("APPDATA", "."), "MCBW")
CONFIG_FILE = os.path.join(STORAGE_DIR, "config.json")

logger = logging.getLogger("MCBW")

# ── Shared state ───────────────────────────────────────────────────────────────
_state = {
    "sw": 0, "sh": 0,
    "bubble_x": 0, "bubble_y": 0,
    "chat_w": CHAT_W, "chat_h": CHAT_H,
    "chat_open":  False,
    "open_req":   False,
    "close_req":  False,
    "webview_ready": False,
    "unread": 0,
    "last_sender": "",
    "last_preview": "",
    "notify_req": False,
    "lift_bubble_req": False,
    "saved_bubble_y": -1,
    "bubble_move_req": -1,
    "group_sender": "",
    "group_time": 0.0,
    "group_count": 0,
    "popup_duration": POPUP_DURATION,
    "muted": False, "dnd_until": 0.0, "always_on_top": True,
    "hide_badge": False, "download_dir": "",
    "bubble_size_req": 0, "refresh_req": False,
}
_lock = threading.Lock()
_shutdown_event = threading.Event()
_webview_win = None
_devtools_watcher_started = False
_wv_queue = queue.Queue()
_toast_queue = queue.Queue()
_ui_queue = queue.Queue()      # callables to run on the Tk thread
_tray_hwnd = None
_bubble_root = None

# ── Windows helpers ────────────────────────────────────────────────────────────
GWL_EXSTYLE      = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW  = 0x00040000

def _set_toolwindow(hwnd):
    try:
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass


def _create_temp_ico():
    """Convert logo.png to a temp ICO file, return path."""
    try:
        from PIL import Image
        icon_path = _get_asset_path("logo.png")
        if not os.path.exists(icon_path):
            return None
        with Image.open(icon_path) as img:
            img = img.convert("RGBA")
            ico_buf = io.BytesIO()
            img.save(ico_buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
            ico_buf.seek(0)
        ico_path = os.path.join(STORAGE_DIR, "taskbar_icon.ico")
        os.makedirs(STORAGE_DIR, exist_ok=True)
        with open(ico_path, "wb") as f:
            f.write(ico_buf.read())
        return ico_path
    except Exception:
        return None


def _set_app_id():
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MCBW.Messenger")
    except Exception:
        pass


def _fix_system_menu(hwnd):
    """Give the frameless window a valid system menu with real text."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        HWND = ctypes.wintypes.HWND
        HMENU = ctypes.wintypes.HMENU
        user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowPos.argtypes = [
            HWND, HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint
        ]
        user32.GetSystemMenu.argtypes = [HWND, ctypes.c_int]
        user32.GetSystemMenu.restype = HMENU
        user32.GetMenuItemCount.argtypes = [HMENU]
        user32.DeleteMenu.argtypes = [HMENU, ctypes.c_uint, ctypes.c_uint]
        user32.AppendMenuW.argtypes = [
            HMENU, ctypes.c_uint, ctypes.c_uint, ctypes.c_wchar_p
        ]

        GWL_STYLE      = -16
        WS_SYSMENU     = 0x00080000
        SWP_FLAGS      = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020
        MF_STRING      = 0x0000
        MF_BYCOMMAND   = 0x0000
        SC_CLOSE       = 0xF060

        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        user32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_SYSMENU)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_FLAGS)

        user32.GetSystemMenu(hwnd, True)             # reset to the default menu
        hmenu = user32.GetSystemMenu(hwnd, False)
        if not hmenu:
            return

        # remove everything, then add back only what makes sense for this app
        for _ in range(user32.GetMenuItemCount(hmenu)):
            user32.DeleteMenu(hmenu, 0, 0x0400)      # MF_BYPOSITION
        user32.AppendMenuW(hmenu, MF_STRING, SC_CLOSE, "Close window")
    except Exception:
        pass


def _set_taskbar_icon(hwnd):
    try:
        ico_path = _create_temp_ico()
        if not ico_path:
            return
        IMAGE_ICON      = 1
        LR_LOADFROMFILE = 0x00000010
        ICON_SMALL      = 0
        ICON_BIG        = 1
        WM_SETICON      = 0x0080
        hicon = ctypes.windll.user32.LoadImageW(
            None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE
        )
        if hicon:
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon)
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG,   hicon)
    except Exception:
        pass


def _find_webview_hwnd():
    """Find webview HWND by matching our process ID and window title."""
    pid = os.getpid()
    found = [None]

    EnumWindowsProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        ctypes.wintypes.HWND,
        ctypes.wintypes.LPARAM
    )

    def callback(hwnd, _):
        if not ctypes.windll.user32.IsWindowVisible(hwnd):
            return True
        win_pid = ctypes.wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if win_pid.value != pid:
            return True
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 256)
        if "MCBW" in buf.value:
            found[0] = hwnd
            return False
        return True

    ctypes.windll.user32.EnumWindows(EnumWindowsProc(callback), 0)
    return found[0]


def _run_on_webview_ui_thread(win, func):
    """Run func on the WinForms UI thread that owns CoreWebView2.

    CoreWebView2 is STA-bound; touching it from the Tk thread (or from a
    pywebview event callback) raises E_NOINTERFACE.
    """
    try:
        control = win.native.webview
        if control.InvokeRequired:
            from System import Func, Object
            control.Invoke(Func[Object](func))
        else:
            func()
    except Exception as e:
        logger.warning("WebView2 UI-thread call failed: %s", e)


def _devtools_key_watcher():
    """Poll Win32 key states and queue a DevTools open on F12 / Ctrl+Shift+I.

    WebView2 browser accelerator keys stay disabled, so the hotkey must be
    handled here. Only fires while the chat panel itself has focus, on key
    rising edges (no auto-repeat), and at most once per second.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
    user32.GetWindowTextW.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int
    ]
    user32.GetWindowTextW.restype = ctypes.c_int

    keys = (VK_F12, VK_CONTROL, VK_SHIFT, VK_I)
    prev = {vk: False for vk in keys}
    last_open = 0.0

    while not _shutdown_event.is_set():
        pressed = {vk: bool(user32.GetAsyncKeyState(vk) & 0x8000) for vk in keys}
        rising = {vk: pressed[vk] and not prev[vk] for vk in keys}
        prev = pressed

        triggered = rising[VK_F12] or (
            pressed[VK_CONTROL] and pressed[VK_SHIFT] and pressed[VK_I]
            and (rising[VK_CONTROL] or rising[VK_SHIFT] or rising[VK_I])
        )
        if triggered:
            try:
                hwnd = user32.GetForegroundWindow()
                if hwnd:
                    title = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(hwnd, title, 256)
                    # A focused DevTools window must not open a second one.
                    if "DevTools" not in title.value and hwnd == _find_webview_hwnd():
                        with _lock:
                            chat_open = _state["chat_open"]
                        now = time.monotonic()
                        if chat_open and now - last_open >= DEVTOOLS_DEBOUNCE:
                            last_open = now
                            _wv_queue.put(("devtools",))
            except Exception as e:
                logger.warning("DevTools hotkey check failed: %s", e)

        _shutdown_event.wait(DEVTOOLS_POLL_INTERVAL)


# ── System tray icon (Win32 via ctypes) ───────────────────────────────────────
def _tray_thread_main(on_quit_cb, on_open_cb):
    """Create system tray icon and run its message loop."""
    global _tray_hwnd

    from ctypes import wintypes as wt
    user32  = ctypes.WinDLL("user32", use_last_error=True)   # private copy
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    # --- proper 64-bit prototypes (this is the actual fix) ---
    user32.CreatePopupMenu.restype  = wt.HMENU
    user32.AppendMenuW.argtypes     = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
    user32.AppendMenuW.restype      = wt.BOOL
    user32.TrackPopupMenu.argtypes  = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wt.HWND, ctypes.c_void_p]
    user32.TrackPopupMenu.restype   = wt.UINT
    user32.DestroyMenu.argtypes     = [wt.HMENU]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.PostMessageW.argtypes    = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DestroyWindow.argtypes   = [wt.HWND]
    user32.DefWindowProcW.argtypes  = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype   = ctypes.c_ssize_t        # LRESULT is pointer-sized

    WM_TRAYICON   = 0x0400 + 20
    WM_RBUTTONUP  = 0x0205
    WM_LBUTTONDBLCLK = 0x0203
    NIF_MESSAGE   = 0x01
    NIF_ICON      = 0x02
    NIF_TIP       = 0x04
    NIM_ADD       = 0x00
    NIM_DELETE    = 0x02
    IMAGE_ICON    = 1
    LR_LOADFROMFILE = 0x10
    TPM_RETURNCMD = 0x0100
    TPM_RIGHTBUTTON = 0x02
    SW_HIDE       = 0
    WS_POPUP      = 0x80000000

    class _NID(ctypes.Structure):
        _fields_ = [
            ("cbSize",           ctypes.c_uint),
            ("hWnd",             ctypes.c_void_p),
            ("uID",              ctypes.c_uint),
            ("uFlags",           ctypes.c_uint),
            ("uCallbackMessage", ctypes.c_uint),
            ("hIcon",            ctypes.c_void_p),
            ("szTip",            ctypes.c_wchar * 128),
        ]

    @ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.wintypes.HWND,
                         ctypes.wintypes.UINT, ctypes.wintypes.WPARAM,
                         ctypes.wintypes.LPARAM)
    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            if event == WM_RBUTTONUP:
                pt = ctypes.wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                menu = _tray_menu_build(user32)
                flags = TPM_RETURNCMD | TPM_RIGHTBUTTON
                if pt.y > user32.GetSystemMetrics(1) // 2:
                    flags |= 0x0020          # open upwards from the tray
                cmd = user32.TrackPopupMenu(menu, flags, pt.x, pt.y, 0, hwnd, None)
                user32.PostMessageW(hwnd, 0x0000, 0, 0)
                user32.DestroyMenu(menu)
                if cmd:
                    _tray_command(cmd, on_quit_cb, on_open_cb)
                return 0
            elif event == WM_LBUTTONDBLCLK:
                on_open_cb()
                return 0
        elif msg == 0x0012:
            user32.DestroyWindow(hwnd)
            return 0
        elif msg == 0x0002:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _cb_ref = wnd_proc

    class WNDCLASS(ctypes.Structure):
        _fields_ = [
            ("style",         ctypes.c_uint),
            ("lpfnWndProc",   ctypes.c_size_t),
            ("cbClsExtra",    ctypes.c_int),
            ("cbWndExtra",    ctypes.c_int),
            ("hInstance",     ctypes.c_size_t),
            ("hIcon",         ctypes.c_size_t),
            ("hCursor",       ctypes.c_size_t),
            ("hbrBackground", ctypes.c_size_t),
            ("lpszMenuName",  ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
        ]

    try:
        wc = WNDCLASS()
        ctypes.memset(ctypes.addressof(wc), 0, ctypes.sizeof(wc))
        wc.style         = 0
        wc.lpfnWndProc   = ctypes.cast(wnd_proc, ctypes.c_void_p).value
        wc.cbClsExtra    = 0
        wc.cbWndExtra    = 0
        wc.hInstance     = kernel32.GetModuleHandleW(None)
        wc.hIcon         = 0
        wc.hCursor       = 0
        wc.hbrBackground = 0
        wc.lpszMenuName  = None
        wc.lpszClassName = "MCBW_TrayIcon"
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            return

        hwnd = user32.CreateWindowExW(
            0, atom, "MCBW Tray", WS_POPUP,
            0, 0, 0, 0,
            None, 0, kernel32.GetModuleHandleW(None), None
        )
        if not hwnd:
            return
        user32.ShowWindow(hwnd, SW_HIDE)
        _tray_hwnd = hwnd

        ico_path = _create_temp_ico()
        hicon = None
        if ico_path:
            hicon = user32.LoadImageW(None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
        if not hicon:
            hicon = user32.LoadIconW(None, 32512)

        nid = _NID()
        nid.cbSize           = ctypes.sizeof(_NID)
        nid.hWnd             = hwnd
        nid.uID              = 1
        nid.uFlags           = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon            = hicon
        nid.szTip            = "Messenger Chat Bubbles"
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        msg = ctypes.wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        _tray_hwnd = None
    except Exception as e:
        _tray_hwnd = None


# ── Config helpers ─────────────────────────────────────────────────────────────
def load_config():
    global BUBBLE_SIZE
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                data = json.load(f)
                with _lock:
                    if "width" in data:
                        _state["chat_w"] = max(300, min(MAX_CHAT_W, int(data["width"])))
                    if "height" in data:
                        _state["chat_h"] = max(400, min(MAX_CHAT_H, int(data["height"])))
                    if "bubble_y" in data:
                        _state["saved_bubble_y"] = data["bubble_y"]
                    if "popup_duration" in data:
                        _state["popup_duration"] = max(2000, min(15000, int(data["popup_duration"])))
                    if "muted" in data:         _state["muted"] = bool(data["muted"])
                    if "always_on_top" in data: _state["always_on_top"] = bool(data["always_on_top"])
                    if "hide_badge" in data:    _state["hide_badge"] = bool(data["hide_badge"])
                    if "download_dir" in data:  _state["download_dir"] = str(data["download_dir"])
                    if "bubble_size" in data:   BUBBLE_SIZE = max(32, min(96, int(data["bubble_size"])))
        except Exception:
            pass


def save_config(w, h):
    if w > 100 and h > 100:
        try:
            os.makedirs(STORAGE_DIR, exist_ok=True)
            with _lock:
                by = _state["bubble_y"]
                pd = _state["popup_duration"]
                extra = {k: _state[k] for k in ("muted", "always_on_top", "hide_badge", "download_dir")}
            with open(CONFIG_FILE, "w") as f:
                json.dump({"width": w, "height": h, "bubble_y": by,
                           "popup_duration": pd, "bubble_size": BUBBLE_SIZE, **extra}, f)
        except Exception:
            pass


# ── CSS/JS injected into Messenger ────────────────────────────────────────────
HIDE_SCROLLBAR_CSS = """
(function() {
    var style = document.createElement('style');
    style.textContent = `
        * { scrollbar-width: none !important; }
        *::-webkit-scrollbar { display: none !important; width: 0 !important; }
    `;
    document.head.appendChild(style);
})();
"""

HIDE_SIDEBAR_CSS = """
(function() {
    var style = document.createElement('style');
    style.textContent = `
        [aria-label="Inbox switcher"] { display: none !important; }
        [aria-label="Thread list"] { margin-left: 0 !important; }
    `;
    document.head.appendChild(style);
})();
"""

FORCE_SELECT_CSS = """
(function() {
    var style = document.createElement('style');
    style.textContent = `
        *, *::before, *::after {
            -webkit-user-select: text !important;
            -moz-user-select: text !important;
            -ms-user-select: text !important;
            user-select: text !important;
        }
    `;
    document.head.appendChild(style);
})();
"""

FLATTEN_LAYOUT_JS = """
(function() {
    if (window.__flattenInstalled__) return;
    window.__flattenInstalled__ = true;

    var style = document.createElement('style');
    style.textContent = `
        .__flat__ {
            padding: 0 !important;
            margin: 0 !important;
            border: 0 !important;
            border-radius: 0 !important;
            gap: 0 !important;
            box-shadow: none !important;
            max-width: none !important;
        }
        .__nomar__ { margin: 0 !important; width: 100% !important; }
        .__fullh__ {
            height: 100vh !important;
            max-height: none !important;
        }
        html, body { margin: 0 !important; padding: 0 !important; }
    `;
    document.head.appendChild(style);

    function flattenChat() {
        var main = document.querySelector('[role="main"]');
        var log = main && main.querySelector('[role="log"]');
        if (!log) return;
        var mh = main.getBoundingClientRect().height;
        var el = log.parentElement;
        while (el && el !== main) {
            var cs = getComputedStyle(el);
            var r = el.getBoundingClientRect();

            // positive margins (the 16px left gap). Negative ones are intentional, leave them.
            var hasMargin = ['Left', 'Right', 'Top', 'Bottom'].some(function(s) {
                return parseFloat(cs['margin' + s]) > 0;
            });
            if (hasMargin) el.classList.add('__nomar__');

            // wrappers almost as tall as the panel but a bit short (the 32px bottom gap)
            var short = mh - r.height;
            if (short > 2 && short < 64 && r.height > mh * 0.85) {
                el.classList.add('__fullh__');
            }
            el = el.parentElement;
        }
    }

    function flatten() {
        var targets = document.querySelectorAll(
            '[role="main"], [role="navigation"], [aria-label="Thread list"]'
        );
        targets.forEach(function(t) {
            t.classList.add('__flat__');
            var el = t.parentElement;
            while (el && el !== document.body) {
                el.classList.add('__flat__');
                el = el.parentElement;
            }
        });

        // the wrappers that carry the fixed 572px height
        var nav = document.querySelector('[role="navigation"][aria-label="Thread list"]');
        if (nav) {
            var p1 = nav.parentElement;            // flex row holding nav + main
            var p2 = p1 && p1.parentElement;       // relative block around it
            [nav, p1, p2].forEach(function(e) {
                if (e) e.classList.add('__fullh__');
            });
        }

        flattenChat();
    }

    flatten();
    var pending = false;
    new MutationObserver(function() {
        if (pending) return;
        pending = true;
        setTimeout(function() { pending = false; flatten(); }, 150);
    }).observe(document.body, { childList: true, subtree: true });
})();
"""

UNREAD_JS = """
(function() {
    var result = { unread: 0, sender: '', preview: '' };
    try {
        var rows = document.querySelectorAll('[role="row"]');
        var unreadRows = [];
        rows.forEach(function(row) {
            var text = row.textContent || '';
            if (text.indexOf('Unread message:') !== -1) {
                unreadRows.push(row);
            }
        });
        result.unread = unreadRows.length;
        if (unreadRows.length > 0) {
            var first = unreadRows[0];
            var moreBtn = first.querySelector('[aria-label^="More options for"]');
            if (moreBtn) {
                var lbl = moreBtn.getAttribute('aria-label') || '';
                var m = lbl.match(/More options for (.+)/);
                if (m) result.sender = m[1].trim();
            }
            if (!result.sender) {
                var autoSpans = first.querySelectorAll('span[dir="auto"]');
                for (var i = 0; i < autoSpans.length; i++) {
                    var t = autoSpans[i].textContent.trim();
                    if (t && t.indexOf('Unread message:') === -1 &&
                        t.indexOf('\u00b7') === -1 && t.length > 1) {
                        result.sender = t;
                        break;
                    }
                }
            }
            var allSpans = first.querySelectorAll('span');
            for (var i = 0; i < allSpans.length; i++) {
                var st = allSpans[i].textContent || '';
                if (st.indexOf('Unread message:') !== -1) {
                    var msg = st.replace('Unread message:', '').trim();
                    if (msg) {
                        result.preview = msg.substring(0, 80);
                        break;
                    }
                }
            }
        }
    } catch(e) {}
    return JSON.stringify(result);
})();
"""

RESIZE_GRIP_JS = """
(function() {
    if (document.getElementById('__resize_grip_br__')) return;
    var grBR = document.createElement('div');
    grBR.id = '__resize_grip_br__';
    grBR.style.cssText = 'position:fixed;bottom:0;right:0;width:16px;height:16px;cursor:se-resize;z-index:999999;background:transparent;';
    grBR.addEventListener('mousedown', function(e) {
        e.preventDefault();
        var startX = e.screenX, startY = e.screenY;
        var startW = document.documentElement.clientWidth;
        var startH = document.documentElement.clientHeight;
        function onMove(e) {
            var w = Math.max(300, startW + (e.screenX - startX));
            var h = Math.max(400, startH + (e.screenY - startY));
            window.pywebview.api.resize(w, h);
        }
        function onUp() { document.removeEventListener('mousemove', onMove); document.removeEventListener('mouseup', onUp); }
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
    });
    document.body.appendChild(grBR);
    var grBL = document.createElement('div');
    grBL.id = '__resize_grip_bl__';
    grBL.style.cssText = 'position:fixed;bottom:0;left:0;width:16px;height:16px;cursor:sw-resize;z-index:999999;background:transparent;';
    grBL.addEventListener('mousedown', function(e) {
        e.preventDefault();
        var startX = e.screenX, startY = e.screenY;
        var startW = document.documentElement.clientWidth;
        var startH = document.documentElement.clientHeight;
        var startWinX = window.screenX;
        function onMove(e) {
            var dx = e.screenX - startX, dy = e.screenY - startY;
            var w = Math.max(300, startW - dx);
            var h = Math.max(400, startH + dy);
            window.pywebview.api.resize_and_move(w, h, startWinX + (startW - w));
        }
        function onUp() { document.removeEventListener('mousemove', onMove); document.removeEventListener('mouseup', onUp); }
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
    });
    document.body.appendChild(grBL);
})();
"""


# ── pywebview JS bridge ────────────────────────────────────────────────────────
class Api:
    def __init__(self, win_ref=None):
        self._win = win_ref

    def resize(self, w, h):
        if self._win:
            self._win.resize(int(w), int(h))

    def resize_and_move(self, w, h, x):
        if self._win:
            self._win.resize(int(w), int(h))
            self._win.move(int(x), self._win.y)


# ── Rounded-rect helper for Canvas ─────────────────────────────────────────────
def _draw_rounded_rect(canvas, x1, y1, x2, y2, r, fill, outline=""):
    canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline=outline)
    canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline=outline)
    canvas.create_arc(x1,     y1,     x1 + 2*r, y1 + 2*r, start=90,  extent=90,  fill=fill, outline=outline)
    canvas.create_arc(x2-2*r, y1,     x2,       y1 + 2*r, start=0,   extent=90,  fill=fill, outline=outline)
    canvas.create_arc(x1,     y2-2*r, x1 + 2*r, y2,       start=180, extent=90,  fill=fill, outline=outline)
    canvas.create_arc(x2-2*r, y2-2*r, x2,       y2,       start=270, extent=90,  fill=fill, outline=outline)


# ── Settings / tray-menu helpers ───────────────────────────────────────────────
import webbrowser
import datetime
from ctypes import wintypes as _wt

MESSENGER_URL = "https://www.messenger.com"
GITHUB_URL    = "https://github.com/TofuGG/MCBW"
BUBBLE_SIZES  = {"Small": 44, "Medium": 58, "Large": 72}
RUN_KEY       = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE     = "MCBW"

# strictly-typed user32 (needed so HWND_TOPMOST = -1 is passed as a 64-bit value)
_u32 = ctypes.WinDLL("user32")
_u32.SetWindowPos.argtypes = [_wt.HWND, _wt.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, _wt.UINT]
_u32.SetWindowPos.restype = _wt.BOOL

# menu command IDs
ID_OPEN, ID_RELOAD, ID_MUTE, ID_ONTOP, ID_BADGE = 2001, 2002, 2003, 2004, 2005
ID_RESET, ID_DL_OPEN, ID_DL_CHANGE, ID_STARTUP   = 2006, 2007, 2008, 2009
ID_LOGOUT, ID_ABOUT, ID_QUIT_ITEM                = 2010, 2011, 2012
ID_DND_30, ID_DND_60, ID_DND_TOMORROW, ID_DND_OFF = 2101, 2102, 2103, 2104
ID_SIZE_BASE = 2200   # 2200 + index into BUBBLE_SIZES


def save_settings():
    with _lock:
        w, h = _state["chat_w"], _state["chat_h"]
    save_config(w, h)


def _notifications_blocked():
    with _lock:
        if _state["muted"]:
            return True
        until = _state["dnd_until"]
    return bool(until) and time.time() < until


def _tomorrow_morning():
    t = (datetime.datetime.now() + datetime.timedelta(days=1)).replace(
        hour=8, minute=0, second=0, microsecond=0)
    return t.timestamp()


# -- Always on top ---------------------------------------------------------------
def _apply_topmost():
    with _lock:
        flag = _state["always_on_top"]
    try:
        _webview_win.on_top = flag          # works on newer pywebview, harmless otherwise
    except Exception:
        pass
    hwnd = _find_webview_hwnd()             # only finds the window while it is visible
    if hwnd:
        SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x1, 0x2, 0x10
        _u32.SetWindowPos(hwnd, -1 if flag else -2, 0, 0, 0, 0,
                          SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)


# -- Start with Windows ----------------------------------------------------------
def _startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")   # no console window
    if os.path.exists(pyw):
        exe = pyw
    return f'"{exe}" "{os.path.abspath(sys.argv[0])}"'


def _is_startup_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
        return True
    except Exception:
        return False


def _set_startup(enable):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_VALUE)
                except FileNotFoundError:
                    pass
    except Exception:
        pass


# -- Downloads -------------------------------------------------------------------
def _default_download_dir():
    return os.path.join(os.path.expanduser("~"), "Downloads")


def _get_download_dir():
    with _lock:
        d = _state.get("download_dir") or ""
    d = d or _default_download_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = _default_download_dir()
    return d


def _choose_download_dir():
    """Runs on the Tk thread (queued through _ui_queue)."""
    from tkinter import filedialog
    path = filedialog.askdirectory(parent=_bubble_root, title="Choose download folder",
                                   initialdir=_get_download_dir(), mustexist=True)
    if path:
        path = os.path.normpath(path)
        with _lock:
            _state["download_dir"] = path
        save_settings()
        _toast_queue.put("Downloads now save to: " + path)


# -- Other actions ---------------------------------------------------------------
def _reset_window():
    with _lock:
        _state["chat_w"], _state["chat_h"] = CHAT_W, CHAT_H
        _state["bubble_move_req"] = _state["sh"] // 6
    try:
        _webview_win.resize(CHAT_W, CHAT_H)
    except Exception:
        pass
    save_settings()
    _toast_queue.put("Window size and position reset")


def _logout_flow():
    MB_YESNO, MB_ICONWARNING, MB_TOPMOST, IDYES = 0x4, 0x30, 0x40000, 6
    r = ctypes.windll.user32.MessageBoxW(
        None, "Log out of Messenger and clear the saved session?\n\n"
              "You will need to log in again.",
        "MCBW", MB_YESNO | MB_ICONWARNING | MB_TOPMOST)
    if r != IDYES:
        return
    try:
        _webview_win.clear_cookies()
    except AttributeError:
        ctypes.windll.user32.MessageBoxW(
            None, "Your pywebview version can't clear cookies.\n"
                  "Run:  pip install -U pywebview", "MCBW", MB_TOPMOST)
        return
    except Exception:
        pass
    try:
        _webview_win.evaluate_js("try{localStorage.clear();sessionStorage.clear();}catch(e){}")
    except Exception:
        pass
    try:
        _webview_win.load_url(MESSENGER_URL)
    except Exception:
        pass


# -- Tray menu -------------------------------------------------------------------
def _tray_menu_build(u):
    """Build the right-click menu. `u` is the typed user32 from _tray_thread_main."""
    MF_GRAYED, MF_CHECKED, MF_POPUP, MF_SEP = 0x1, 0x8, 0x10, 0x800

    def add(m, text, cid, checked=False, grayed=False):
        flags = (MF_CHECKED if checked else 0) | (MF_GRAYED if grayed else 0)
        u.AppendMenuW(m, flags, cid, text)

    def sep(m):
        u.AppendMenuW(m, MF_SEP, 0, None)

    def sub(parent, text):
        h = u.CreatePopupMenu()
        u.AppendMenuW(parent, MF_POPUP, h, text)
        return h

    with _lock:
        unread   = _state["unread"]
        muted    = _state["muted"]
        until    = _state["dnd_until"]
        topmost  = _state["always_on_top"]
        no_badge = _state["hide_badge"]
    dnd_active = until > time.time()
    size = BUBBLE_SIZE

    menu = u.CreatePopupMenu()

    # info line
    if unread:
        add(menu, f"{unread} unread chat{'s' if unread != 1 else ''}", 0, grayed=True)
    else:
        add(menu, "No unread chats", 0, grayed=True)
    sep(menu)

    add(menu, "Open Messenger", ID_OPEN)
    add(menu, "Reload Messenger", ID_RELOAD)
    sep(menu)

    # notifications
    add(menu, "Mute notifications", ID_MUTE, checked=muted)
    if dnd_active:
        t = time.strftime("%I:%M %p", time.localtime(until)).lstrip("0")
        dnd = sub(menu, f"Do not disturb (until {t})")
        add(dnd, "Turn off", ID_DND_OFF)
        sep(dnd)
    else:
        dnd = sub(menu, "Do not disturb for...")
    add(dnd, "30 minutes", ID_DND_30)
    add(dnd, "1 hour", ID_DND_60)
    add(dnd, "Until tomorrow (8:00 AM)", ID_DND_TOMORROW)
    sep(menu)

    # appearance / window
    sz = sub(menu, "Bubble size")
    for i, (name, px) in enumerate(BUBBLE_SIZES.items()):
        add(sz, name, ID_SIZE_BASE + i, checked=(px == size))
    add(menu, "Always on top", ID_ONTOP, checked=topmost)
    add(menu, "Hide unread badge", ID_BADGE, checked=no_badge)
    add(menu, "Reset window size and position", ID_RESET)
    sep(menu)

    # downloads / system
    dl = sub(menu, "Downloads")
    add(dl, "Open folder", ID_DL_OPEN)
    add(dl, "Change folder...", ID_DL_CHANGE)
    add(menu, "Start with Windows", ID_STARTUP, checked=_is_startup_enabled())
    add(menu, "Log out / Clear session...", ID_LOGOUT)
    sep(menu)

    add(menu, "About MCBW (GitHub)", ID_ABOUT)
    add(menu, "Quit", ID_QUIT_ITEM)
    return menu


def _tray_command(cmd, on_quit_cb, on_open_cb):
    if cmd == ID_QUIT_ITEM:
        on_quit_cb()
    elif cmd == ID_OPEN:
        on_open_cb()
    elif cmd == ID_RELOAD:
        try:
            _webview_win.load_url(MESSENGER_URL)
        except Exception:
            pass
    elif cmd == ID_MUTE:
        with _lock:
            _state["muted"] = not _state["muted"]
            muted = _state["muted"]
        save_settings()
        _toast_queue.put("Notifications muted" if muted else "Notifications on")
    elif cmd in (ID_DND_30, ID_DND_60, ID_DND_TOMORROW, ID_DND_OFF):
        if cmd == ID_DND_30:
            until, msg = time.time() + 30 * 60, "Do not disturb for 30 minutes"
        elif cmd == ID_DND_60:
            until, msg = time.time() + 60 * 60, "Do not disturb for 1 hour"
        elif cmd == ID_DND_TOMORROW:
            until, msg = _tomorrow_morning(), "Do not disturb until tomorrow 8:00 AM"
        else:
            until, msg = 0.0, "Do not disturb off"
        with _lock:
            _state["dnd_until"] = until
        _toast_queue.put(msg)
    elif ID_SIZE_BASE <= cmd < ID_SIZE_BASE + len(BUBBLE_SIZES):
        px = list(BUBBLE_SIZES.values())[cmd - ID_SIZE_BASE]
        with _lock:
            _state["bubble_size_req"] = px
    elif cmd == ID_ONTOP:
        with _lock:
            _state["always_on_top"] = not _state["always_on_top"]
        save_settings()
        _apply_topmost()
    elif cmd == ID_BADGE:
        with _lock:
            _state["hide_badge"] = not _state["hide_badge"]
            _state["refresh_req"] = True
        save_settings()
    elif cmd == ID_RESET:
        _reset_window()
    elif cmd == ID_DL_OPEN:
        try:
            os.startfile(_get_download_dir())
        except Exception:
            pass
    elif cmd == ID_DL_CHANGE:
        _ui_queue.put(_choose_download_dir)
    elif cmd == ID_STARTUP:
        _set_startup(not _is_startup_enabled())
    elif cmd == ID_LOGOUT:
        threading.Thread(target=_logout_flow, daemon=True).start()
    elif cmd == ID_ABOUT:
        webbrowser.open(GITHUB_URL)

# ── Bubble thread ──────────────────────────────────────────────────────────────
class BubbleThread(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.root   = None
        self.canvas = None
        self.popup  = None
        self._popup_canvas = None
        self._popup_sender_id = None
        self._popup_preview_id = None
        self._popup_after_id = None
        self._popup_fade_id = None
        self._hover_timer = None
        self._quit_func = None

    def run(self):
        global _bubble_root
        self.root = root = tk.Tk()
        _bubble_root = root
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-toolwindow", True)
        root.config(bg="#010101")
        root.attributes("-transparentcolor", "#010101")

        try:
            from PIL import Image, ImageTk
            logo_path = _get_asset_path("logo.png")
            if os.path.exists(logo_path):
                with Image.open(logo_path) as img:
                    icon_photo = ImageTk.PhotoImage(img.convert("RGBA"))
                root.iconphoto(True, icon_photo)
                root._icon_photo = icon_photo
        except Exception:
            pass

        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        with _lock:
            _state["sw"] = sw
            _state["sh"] = sh

        x = sw - BUBBLE_SIZE - SNAP_MARGIN
        y = sh // 6
        with _lock:
            saved_y = _state.get("saved_bubble_y", -1)
        if saved_y != -1:
            y = max(0, min(saved_y, sh - TASKBAR_H - BUBBLE_SIZE))

        with _lock:
            _state["bubble_x"] = x
            _state["bubble_y"] = y

        root.geometry(f"{BUBBLE_SIZE}x{BUBBLE_SIZE}+{x}+{y}")

        self.canvas = canvas = tk.Canvas(root, width=BUBBLE_SIZE, height=BUBBLE_SIZE,
                                         bg="#010101", highlightthickness=0)
        canvas.pack()

        self._unread = 0

        def load_logo(size):
            try:
                from PIL import Image, ImageTk
                logo_path = _get_asset_path("logo.png")
                if os.path.exists(logo_path):
                    with Image.open(logo_path) as img:
                        icon_size = size - 16
                        return ImageTk.PhotoImage(
                            img.convert("RGBA").resize((icon_size, icon_size), Image.LANCZOS)
                        )
            except Exception:
                pass
            return None

        self._logo_img = load_logo(BUBBLE_SIZE)

        def draw(color, unread=0):
            canvas.delete("all")
            if self._logo_img:
                canvas.create_image(BUBBLE_SIZE // 2, BUBBLE_SIZE // 2,
                                    image=self._logo_img, anchor="center")
            else:
                pad = 3
                canvas.create_oval(pad, pad, BUBBLE_SIZE - pad, BUBBLE_SIZE - pad,
                                   fill=color, outline="", width=0)
            if unread > 0 and not _state.get("hide_badge"):
                bx, by = BUBBLE_SIZE - 14, 6
                canvas.create_oval(bx - 9, by - 9, bx + 9, by + 9,
                                   fill="#ff3b30", outline="white", width=1.5)
                label = str(unread) if unread < 100 else "99+"
                canvas.create_text(bx, by, text=label,
                                   font=("Helvetica", 8, "bold"), fill="white")

        self._draw = draw
        draw(BUBBLE_COLOR)

        def apply_bubble_size(n):
            nonlocal x, y
            global BUBBLE_SIZE
            BUBBLE_SIZE = n
            with _lock:
                cur_sw = _state["sw"]
            x = SNAP_MARGIN if x < cur_sw // 2 else cur_sw - n - SNAP_MARGIN
            y = max(0, min(y, sh - TASKBAR_H - n))
            self._logo_img = load_logo(n)
            canvas.config(width=n, height=n)
            root.geometry(f"{n}x{n}+{x}+{y}")
            draw(BUBBLE_COLOR, self._unread)
            with _lock:
                _state["bubble_x"] = x
                _state["bubble_y"] = y
            save_settings()

        bubble_save_timer = [None]

        def schedule_bubble_save():
            if bubble_save_timer[0]:
                bubble_save_timer[0].cancel()
            def _do_save():
                with _lock:
                    w, h = _state["chat_w"], _state["chat_h"]
                save_config(w, h)
            t = threading.Timer(1.0, _do_save)
            t.daemon = True
            bubble_save_timer[0] = t
            t.start()

        drag = {"sx": 0, "sy": 0, "moved": False, "press_x": 0, "press_y": 0}

        def on_press(e):
            drag["sx"] = e.x_root - x
            drag["sy"] = e.y_root - y
            drag["moved"] = False
            drag["press_x"] = e.x_root
            drag["press_y"] = e.y_root

        def on_motion(e):
            nonlocal x, y
            if not drag["moved"]:
                dx = abs(e.x_root - drag["press_x"])
                dy = abs(e.y_root - drag["press_y"])
                if dx < DRAG_THRESHOLD and dy < DRAG_THRESHOLD:
                    return
                drag["moved"] = True
                with _lock:
                    if _state["chat_open"]:
                        _state["close_req"] = True
            x = e.x_root - drag["sx"]
            y = e.y_root - drag["sy"]
            y = max(0, min(y, sh - TASKBAR_H - BUBBLE_SIZE))
            root.geometry(f"+{x}+{y}")
            with _lock:
                _state["bubble_x"] = x
                _state["bubble_y"] = y
            schedule_bubble_save()

        def on_release(e):
            if drag["moved"]:
                snap()
            else:
                toggle()

        def snap():
            with _lock:
                cur_sw = _state["sw"]
            target = SNAP_MARGIN if x < cur_sw // 2 else cur_sw - BUBBLE_SIZE - SNAP_MARGIN
            dx = (target - x) / 8
            def step(n):
                nonlocal x
                if n == 0:
                    with _lock:
                        if _state["chat_open"]:
                            _state["close_req"] = True
                    return
                x = int(x + dx)
                root.geometry(f"+{x}+{y}")
                with _lock:
                    _state["bubble_x"] = x
                root.after(14, lambda: step(n - 1))
            step(8)

        def toggle():
            self._dismiss_popup(animate=False)
            with _lock:
                is_open = _state["chat_open"]
            if is_open:
                with _lock:
                    _state["close_req"] = True
            else:
                with _lock:
                    _state["open_req"] = True

        def _quit():
            if _shutdown_event.is_set():
                return
            def _do_quit():
                if _shutdown_event.is_set():
                    return
                _shutdown_event.set()
                try:
                    with _lock:
                        w = _state.get("chat_w", CHAT_W)
                        h = _state.get("chat_h", CHAT_H)
                    save_config(w, h)
                except Exception:
                    pass
                self._dismiss_popup(animate=False)
                try:
                    if _bubble_root:
                        _bubble_root.after(0, _bubble_root.quit)
                except Exception:
                    pass
                try:
                    if _webview_win:
                        _webview_win.destroy()
                except Exception:
                    pass
            root.after(500, _do_quit)

        canvas.bind("<ButtonPress-1>",   on_press)
        canvas.bind("<B1-Motion>",       on_motion)
        canvas.bind("<ButtonRelease-1>", on_release)
        canvas.bind("<ButtonPress-3>", lambda e: _quit())
        self._quit_func = _quit

        def on_hover_enter(e):
            draw(BUBBLE_HOVER, self._unread)
            def _show():
                with _lock:
                    unread = _state["unread"]
                if unread > 0:
                    with _lock:
                        sender  = _state["last_sender"]
                        preview = _state["last_preview"]
                    self._show_popup(sender, preview, x, y,
                                     root.winfo_screenwidth())
            self._hover_timer = root.after(HOVER_DELAY, _show)

        def on_hover_leave(e):
            draw(BUBBLE_COLOR, self._unread)
            if self._hover_timer:
                try:
                    root.after_cancel(self._hover_timer)
                except Exception:
                    pass
                self._hover_timer = None

        canvas.bind("<Enter>", on_hover_enter)
        canvas.bind("<Leave>", on_hover_leave)

        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        _set_toolwindow(hwnd)

        def _smooth_move_bubble(target_y):
            steps = 8
            dy = (target_y - y) / steps
            def step(n):
                nonlocal y
                if n == 0:
                    y = target_y
                    root.geometry(f"+{x}+{y}")
                    with _lock:
                        _state["bubble_y"] = y
                    schedule_bubble_save()
                    return
                y = int(y + dy)
                root.geometry(f"+{x}+{y}")
                with _lock:
                    _state["bubble_y"] = y
                root.after(14, lambda: step(n - 1))
            step(steps)

        def poll_notify():
            if _shutdown_event.is_set():
                return
            if not self.canvas:
                root.after(500, poll_notify)
                return

            while not _wv_queue.empty():
                try:
                    action = _wv_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    if action[0] == "show":
                        _webview_win.move(action[1], action[2])
                        _webview_win.show()
                        root.after(200, _apply_topmost)
                    elif action[0] == "hide":
                        _webview_win.hide()
                    elif action[0] == "devtools":
                        # OpenDevToolsWindow() creates a separate DevTools
                        # window; CoreWebView2 must be touched on its UI thread.
                        if _webview_win:
                            _run_on_webview_ui_thread(
                                _webview_win,
                                lambda: _webview_win.native.webview.CoreWebView2
                                .OpenDevToolsWindow(),
                            )
                except Exception:
                    pass

            while not _ui_queue.empty():
                try:
                    _ui_queue.get_nowait()()
                except Exception:
                    pass

            while not _toast_queue.empty():
                try:
                    text = _toast_queue.get_nowait()
                except queue.Empty:
                    break
                self._show_toast(text)

            with _lock:
                req         = _state.get("notify_req", False)
                unread      = _state["unread"]
                sender      = _state["last_sender"]
                preview     = _state["last_preview"]
                lift        = _state.get("lift_bubble_req", False)
                move_target = _state.get("bubble_move_req", -1)
                size_req    = _state.get("bubble_size_req", 0)
                refresh     = _state.get("refresh_req", False)
                _state["bubble_size_req"] = 0
                _state["refresh_req"] = False
                if req:
                    _state["notify_req"] = False
                if lift:
                    _state["lift_bubble_req"] = False
                if move_target != -1:
                    _state["bubble_move_req"] = -1

            if move_target != -1:
                _smooth_move_bubble(move_target)

            if lift:
                root.lift()
                root.attributes("-topmost", True)

            if size_req and size_req != BUBBLE_SIZE:
                apply_bubble_size(size_req)

            if unread != self._unread or refresh:
                self._unread = unread
                draw(BUBBLE_COLOR, unread)

            if req and sender and not _notifications_blocked():
                now = time.time()
                with _lock:
                    gs = _state.get("group_sender", "")
                    gt = _state.get("group_time", 0.0)
                    gc = _state.get("group_count", 0)
                    if sender == gs and now - gt < GROUP_WINDOW:
                        gc += 1
                    else:
                        gc = 1
                        gs = sender
                        gt = now
                    _state["group_sender"] = gs
                    _state["group_time"] = gt
                    _state["group_count"] = gc
                    count = gc

                if count > 1:
                    disp_sender  = f"{count} new messages"
                    disp_preview = f"From {sender}: {preview or 'Sent a message'}"
                else:
                    disp_sender  = sender
                    disp_preview = preview
                self._show_popup(disp_sender, disp_preview, x, y,
                                 root.winfo_screenwidth())

            root.after(500, poll_notify)

        root.after(500, poll_notify)
        root.mainloop()

    # ── Notification popup ─────────────────────────────────────────────────────
    _POPUP_TRANSPARENT = "#f0f0f0"
    _POPUP_BG = "#2a2a2a"
    _POPUP_RADIUS = 16
    _POPUP_W, _POPUP_H = 244, 74

    def _get_popup_duration(self):
        with _lock:
            return _state.get("popup_duration", POPUP_DURATION)

    def _show_popup(self, sender, preview, bx, by, sw):
        if preview and len(preview) > 40:
            preview = preview[:37].rsplit(" ", 1)[0] + "..."

        if self.popup and self._popup_canvas:
            try:
                if self._popup_fade_id:
                    try:
                        self.popup.after_cancel(self._popup_fade_id)
                    except Exception:
                        pass
                    self._popup_fade_id = None
                self.popup.attributes("-alpha", 1.0)
                self._popup_canvas.itemconfigure(self._popup_sender_id, text=sender)
                self._popup_canvas.itemconfigure(self._popup_preview_id,
                                                 text=preview or "Sent a message")
                if self._popup_after_id:
                    self.popup.after_cancel(self._popup_after_id)
                self._popup_after_id = self.popup.after(
                    self._get_popup_duration(), self._dismiss_popup
                )
                return
            except Exception:
                self._destroy_popup()

        PW, PH = self._POPUP_W, self._POPUP_H
        popup = tk.Toplevel(self.root)
        popup.overrideredirect(True)
        popup.attributes("-topmost", True)
        popup.config(bg=self._POPUP_TRANSPARENT)
        popup.attributes("-transparentcolor", self._POPUP_TRANSPARENT)

        on_right = bx > sw // 2
        px = bx - PW - 6 if on_right else bx + BUBBLE_SIZE + 6
        py = by - 6
        vx = ctypes.windll.user32.GetSystemMetrics(76)
        vy = ctypes.windll.user32.GetSystemMetrics(77)
        vw = ctypes.windll.user32.GetSystemMetrics(78)
        vh = ctypes.windll.user32.GetSystemMetrics(79)
        px = max(vx, min(px, vx + vw - PW))
        py = max(vy, min(py, vy + vh - PH))
        popup.geometry(f"{PW}x{PH}+{px}+{py}")

        canvas = tk.Canvas(popup, width=PW, height=PH, bg=self._POPUP_TRANSPARENT,
                           highlightthickness=0, bd=0)
        canvas.pack()
        _draw_rounded_rect(canvas, 0, 0, PW, PH, self._POPUP_RADIUS,
                           fill=self._POPUP_BG)

        sender_id = canvas.create_text(14, 14, text=sender, anchor="nw",
                                       fill="#ffffff", font=("Segoe UI", 9, "bold"),
                                       width=PW - 28)
        preview_id = canvas.create_text(14, 36, text=preview or "Sent a message",
                                        anchor="nw", fill="#aaaaaa",
                                        font=("Segoe UI", 9), width=PW - 28)

        def on_popup_click(e):
            self._dismiss_popup(animate=False)
            with _lock:
                _state["open_req"] = True

        canvas.bind("<Button-1>", on_popup_click)
        canvas.config(cursor="hand2")

        popup.attributes("-alpha", 0.0)
        def fade_in(alpha=0.0):
            alpha = min(alpha + 0.1, 1.0)
            try:
                popup.attributes("-alpha", alpha)
            except Exception:
                return
            if alpha < 1.0:
                popup.after(30, lambda: fade_in(alpha))
        fade_in()

        self._popup_after_id = popup.after(
            self._get_popup_duration(), self._dismiss_popup
        )
        self.popup = popup
        self._popup_canvas = canvas
        self._popup_sender_id = sender_id
        self._popup_preview_id = preview_id

    def _dismiss_popup(self, animate=True):
        if not self.popup:
            return
        if self._popup_after_id:
            try:
                self.popup.after_cancel(self._popup_after_id)
            except Exception:
                pass
            self._popup_after_id = None
        if self._popup_fade_id:
            try:
                self.popup.after_cancel(self._popup_fade_id)
            except Exception:
                pass
            self._popup_fade_id = None

        if animate:
            self._start_fade_out()
        else:
            self._destroy_popup()

    def _start_fade_out(self):
        def step(alpha=1.0):
            alpha = max(alpha - 0.15, 0.0)
            try:
                self.popup.attributes("-alpha", alpha)
            except Exception:
                alpha = 0.0
            if alpha > 0.0:
                self._popup_fade_id = self.popup.after(20, lambda: step(alpha))
            else:
                self._destroy_popup()
        step()

    def _destroy_popup(self):
        try:
            if self.popup:
                self.popup.destroy()
        except Exception:
            pass
        self.popup = None
        self._popup_canvas = None
        self._popup_sender_id = None
        self._popup_preview_id = None
        self._popup_after_id = None
        self._popup_fade_id = None

    # ── Download toast (uses BubbleThread's Tk instance) ───────────────────────
    def _show_toast(self, text):
        try:
            toast = tk.Toplevel(self.root)
            toast.overrideredirect(True)
            toast.attributes("-topmost", True)
            toast.config(bg="#2a2a2a")

            lbl = tk.Label(toast, text=text, bg="#2a2a2a", fg="#ddd",
                           font=("Segoe UI", 11), padx=14, pady=8)
            lbl.pack()

            toast.update_idletasks()
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            tw = toast.winfo_width()
            th = toast.winfo_height()
            toast.geometry(f"+{sw - tw - 16}+{sh - th - 48}")

            toast.after(TOAST_DURATION, lambda: self._safe_destroy(toast))
        except Exception:
            pass

    @staticmethod
    def _safe_destroy(win):
        try:
            win.destroy()
        except Exception:
            pass


# ── Main-thread webview logic ──────────────────────────────────────────────────
def _on_loaded(window):
    try:
        window.evaluate_js(HIDE_SCROLLBAR_CSS)
        window.evaluate_js(HIDE_SIDEBAR_CSS)
        window.evaluate_js(FORCE_SELECT_CSS)
        window.evaluate_js(FLATTEN_LAYOUT_JS)   # <- new
    except Exception:
        pass


def _poll_unread(window):
    prev_unread = 0
    prev_sender = ""
    prev_preview = ""
    first_poll = True
    while not _shutdown_event.is_set():
        time.sleep(POLL_INTERVAL)
        if _shutdown_event.is_set():
            break
        with _lock:
            ready = _state["webview_ready"]
        if not ready:
            continue
        try:
            raw = window.evaluate_js(UNREAD_JS)
            if raw:
                data = json.loads(raw)
                unread  = int(data.get("unread", 0))
                sender  = data.get("sender", "")
                preview = data.get("preview", "")

                with _lock:
                    _state["unread"] = unread
                    open_ = _state["chat_open"]
                    new_msgs = unread > prev_unread
                    content_changed = (unread > 0 and sender and
                        (sender != prev_sender or preview != prev_preview))
                    if not first_poll and (new_msgs or content_changed):
                        _state["last_sender"]  = sender
                        _state["last_preview"] = preview
                        if not open_:
                            _state["notify_req"] = True
                first_poll = False
                prev_unread = unread
                prev_sender = sender
                prev_preview = preview
        except Exception as e:
            logger.debug("unread poll error: %s", e)


def run_webview():
    global _webview_win, _devtools_watcher_started
    os.environ["WEBVIEW2_USER_DATA_FOLDER"] = STORAGE_DIR

    with _lock:
        chat_w = _state["chat_w"]
        chat_h = _state["chat_h"]

    resize_timer = [None]
    api = Api()

    win = webview.create_window(
        "MCBW - Messenger",
        "https://www.messenger.com",
        x=-9999, y=-9999,
        width=chat_w, height=chat_h,
        frameless=True,
        resizable=True,
        on_top=_state["always_on_top"],
        shadow=True,
        easy_drag=False,
        hidden=True,
        js_api=api,
    )

    api._win = win
    _webview_win = win

    _poll_started = [False]
    _download_hooked = [False]

    def on_loaded():
        _on_loaded(win)
        win.evaluate_js(RESIZE_GRIP_JS)

        # DevTools is opened explicitly by _devtools_key_watcher via
        # CoreWebView2.OpenDevToolsWindow(); no WebView2 setting changes needed.
        # (CoreWebView2 is UI-thread-bound and cannot be touched from here.)
        if not _download_hooked[0]:
            _download_hooked[0] = True
            try:
                def on_download_starting(sender, args):
                    try:
                        filename = os.path.basename(args.ResultFilePath)
                        args.ResultFilePath = os.path.join(_get_download_dir(), filename)
                        _toast_queue.put(f"Downloaded: {filename}")
                    except Exception:
                        pass

                def hook_download():
                    win.native.webview.CoreWebView2.DownloadStarting += on_download_starting

                _run_on_webview_ui_thread(win, hook_download)
            except Exception:
                pass

        with _lock:
            _state["webview_ready"] = True
        if not _poll_started[0]:
            _poll_started[0] = True
            threading.Thread(target=_poll_unread, args=(win,), daemon=True).start()

            def attach_icon():
                time.sleep(0.5)
                hwnd = _find_webview_hwnd()
                if hwnd:
                    _set_taskbar_icon(hwnd)
                    _fix_system_menu(hwnd)
            threading.Thread(target=attach_icon, daemon=True).start()

    def on_resized(width, height):
        with _lock:
            _state["chat_w"] = width
            _state["chat_h"] = height
            _state["lift_bubble_req"] = True
        if resize_timer[0]:
            resize_timer[0].cancel()
        t = threading.Timer(1.0, lambda: save_config(width, height))
        t.daemon = True
        resize_timer[0] = t
        t.start()

    win.events.loaded += on_loaded
    win.events.resized += on_resized

    with _lock:
        start_devtools_watcher = not _devtools_watcher_started
        if start_devtools_watcher:
            _devtools_watcher_started = True
    if start_devtools_watcher:
        threading.Thread(target=_devtools_key_watcher, daemon=True).start()

    def watcher():
        while not _shutdown_event.is_set():
            time.sleep(0.15)
            with _lock:
                open_req  = _state["open_req"]
                close_req = _state["close_req"]
                if open_req:
                    _state["open_req"]  = False
                if close_req:
                    _state["close_req"] = False

            if open_req:
                try:
                    with _lock:
                        bx2 = _state["bubble_x"]
                        by2 = _state["bubble_y"]
                        sw2 = _state["sw"]
                        sh2 = _state["sh"]
                        current_w = _state["chat_w"]
                        current_h = _state["chat_h"]

                    if bx2 > sw2 // 2:
                        cx2 = bx2 - current_w + BUBBLE_SIZE
                    else:
                        cx2 = bx2
                    cx2 = max(0, min(cx2, sw2 - current_w))

                    cy2 = by2 + BUBBLE_SIZE + 8
                    if cy2 + current_h > sh2 - TASKBAR_H:
                        new_by2 = max(0, sh2 - TASKBAR_H - current_h - BUBBLE_SIZE - 8)
                        cy2 = new_by2 + BUBBLE_SIZE + 8
                        with _lock:
                            _state["bubble_move_req"] = new_by2

                    cy2 = max(0, cy2)

                    _wv_queue.put(("show", cx2, cy2))
                    with _lock:
                        _state["chat_open"] = True
                        _state["lift_bubble_req"] = True
                except Exception:
                    pass

            if close_req:
                try:
                    _wv_queue.put(("hide",))
                    with _lock:
                        _state["chat_open"] = False
                except Exception:
                    pass

    threading.Thread(target=watcher, daemon=True).start()

    def _save_on_exit():
        with _lock:
            w, h = _state["chat_w"], _state["chat_h"]
        save_config(w, h)
    atexit.register(_save_on_exit)

    webview.settings['ALLOW_DOWNLOADS'] = True
    webview.start(
        storage_path=STORAGE_DIR,
        private_mode=False,
    )


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    _set_app_id()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    load_config()

    bubble = BubbleThread()
    bubble.start()

    while not _shutdown_event.is_set():
        with _lock:
            if _state["sw"]:
                break
        time.sleep(0.05)

    def _open_chat():
        with _lock:
            if not _state["chat_open"]:
                _state["open_req"] = True

    def _on_quit():
        if bubble._quit_func and _bubble_root:
            _bubble_root.after(0, bubble._quit_func)

    tray = threading.Thread(target=_tray_thread_main,
                            args=(_on_quit, _open_chat), daemon=True)
    tray.start()

    print("Chat Bubble running — click the blue bubble!")
    print("Use tray icon or right-click bubble to quit.\n")

    run_webview()

    _shutdown_event.set()
    if _tray_hwnd:
        try:
            ctypes.windll.user32.PostMessageW(_tray_hwnd, 0x0012, 0, 0)
        except Exception:
            pass
    time.sleep(0.5)


if __name__ == "__main__":
    main()
