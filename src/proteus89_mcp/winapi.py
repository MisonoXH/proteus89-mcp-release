"""Small, version-independent Win32 layer used by the Proteus 8.9 controller.

No OCR, accessibility tree, or external desktop-control server is required.
The module talks to native menus and controls, captures windows with
PrintWindow, and sends real keyboard/mouse input after making the target
window foreground.  It contains no Proteus-specific business logic.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Iterable

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import win32api
    import win32con
    import win32gui
    import win32process
    import win32ui
    from PIL import Image, ImageGrab

WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
BM_GETCHECK = 0x00F0
BM_CLICK = 0x00F5
SMTO_ABORTIFHUNG = 0x0002
SMTO_BLOCK = 0x0001
PW_RENDERFULLCONTENT = 0x00000002
GA_ROOT = 2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010

_user32: Any = None
_version: Any = None


class WinApiError(RuntimeError):
    """A Win32 operation could not be completed."""


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def to_dict(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "right": self.right, "bottom": self.bottom,
                "width": self.width, "height": self.height}

    @classmethod
    def from_win32(cls, value: tuple[int, int, int, int]) -> "Rect":
        return cls(*value)


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    cls: str
    title: str
    rect: Rect
    visible: bool
    enabled: bool
    iconic: bool
    has_menu: bool
    owner: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "class": self.cls,
            "title": self.title,
            "rect": self.rect.to_dict(),
            "visible": self.visible,
            "enabled": self.enabled,
            "minimized": self.iconic,
            "has_menu": self.has_menu,
            "owner": self.owner,
            "kind": window_kind(self),
        }


@dataclass(frozen=True)
class ControlInfo:
    hwnd: int
    cid: int
    cls: str
    text: str
    rect: Rect
    visible: bool
    enabled: bool
    style: int
    checked: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "control_id": self.cid,
            "class": self.cls,
            "text": self.text,
            "rect": self.rect.to_dict(),
            "visible": self.visible,
            "enabled": self.enabled,
            "checked": self.checked,
        }


@dataclass(frozen=True)
class MenuEntry:
    path: str
    label: str
    command_id: int
    enabled: bool
    checked: bool
    depth: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "label": self.label,
            "command_id": self.command_id,
            "enabled": self.enabled,
            "checked": self.checked,
        }


def ensure_win32() -> None:
    if not IS_WINDOWS:
        raise WinApiError("This MCP server only supports an interactive Windows desktop")
    global _user32, _version
    if _user32 is not None:
        return
    # DPI awareness must be set once, before any geometry or cursor call in
    # this process.  Otherwise GetWindowRect/PrintWindow use virtualized
    # (e.g. 1240x797) pixels while physical mouse coordinates are on a
    # 125%-scaled 1920x1080 desktop, which makes clicks land in the wrong
    # place on Qt/Proteus controls.
    set_dpi_awareness()
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _version = ctypes.WinDLL("version", use_last_error=True)
    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    _user32.SetCursorPos.restype = wintypes.BOOL
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
    for name in ("GetDpiForWindow", "GetDpiForSystem"):
        try:
            fn = getattr(_user32, name)
            fn.restype = wintypes.UINT
            if name == "GetDpiForWindow":
                fn.argtypes = [wintypes.HWND]
        except AttributeError:
            pass

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    _user32.WindowFromPoint.argtypes = [POINT]
    _user32.WindowFromPoint.restype = wintypes.HWND
    globals()["_POINT"] = POINT


_DPI_STATE: dict[str, Any] = {"done": False, "success": False, "awareness": "unknown"}


def set_dpi_awareness() -> bool:
    """Make window rectangles, PrintWindow images and cursor calls physical-pixel consistent.

    Must be called before this process performs geometry/window operations.
    Idempotent; returns True if the process is now per-monitor-v2 aware.
    """
    if not IS_WINDOWS:
        return False
    if _DPI_STATE["done"]:
        return bool(_DPI_STATE["success"])
    _DPI_STATE["done"] = True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            _DPI_STATE.update(success=True, awareness="per-monitor-v2")
            return True
    except (AttributeError, OSError):
        pass
    try:
        if ctypes.WinDLL("user32").SetProcessDPIAware():
            _DPI_STATE.update(success=True, awareness="system-aware")
            return True
    except (AttributeError, OSError):
        pass
    return False


def dpi_info(hwnd: int | None = None) -> dict[str, Any]:
    """Return physical display metrics and DPI awareness used for coordinates."""
    ensure_win32()
    user32 = _user32
    info: dict[str, Any] = {
        "awareness_requested": _DPI_STATE["awareness"],
        "screen_width": int(user32.GetSystemMetrics(0)),
        "screen_height": int(user32.GetSystemMetrics(1)),
        "dpi_awareness_set": bool(_DPI_STATE["success"]),
    }
    try:
        info["system_dpi"] = int(user32.GetDpiForSystem())
        if hwnd:
            info["window_dpi"] = int(user32.GetDpiForWindow(hwnd))
    except Exception:
        pass
    return info


def is_qt_class(cls: str) -> bool:
    return cls == "QWidget" or cls.startswith("Qt") or cls.startswith("QWindow")


def window_kind(window: "WindowInfo") -> str:
    if window.has_menu and window.cls.startswith("LX_APPLN"):
        return "main"
    if window.cls == "#32770":
        return "native_dialog"
    if is_qt_class(window.cls):
        return "qt_dialog" if (window.title or window.owner) else "qt_window"
    if window.cls.startswith("LX_APPLN"):
        return "proteus_window"
    return "window"


def is_dialog_window(window: "WindowInfo") -> bool:
    if window.cls == "#32770":
        return True
    return window.visible and is_qt_class(window.cls) and bool(window.title or window.owner)


def _window_info(hwnd: int) -> WindowInfo:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        rect = win32gui.GetWindowRect(hwnd)
        return WindowInfo(
            hwnd=int(hwnd),
            pid=int(pid),
            cls=win32gui.GetClassName(hwnd),
            title=win32gui.GetWindowText(hwnd),
            rect=Rect.from_win32(rect),
            visible=bool(win32gui.IsWindowVisible(hwnd)),
            enabled=bool(win32gui.IsWindowEnabled(hwnd)),
            iconic=bool(win32gui.IsIconic(hwnd)),
            has_menu=bool(win32gui.GetMenu(hwnd)),
            owner=int(win32gui.GetWindow(hwnd, win32con.GW_OWNER) or 0),
        )
    except win32gui.error as exc:
        raise WinApiError(f"Window {hwnd} is no longer available: {exc}") from exc


_IGNORED_CLASSES = {
    "tooltips_class32",
    "IME",
    "MSCTFIME UI",
    "GDI+ Hook Window Class",
    "OleDdeWndClass",
    "QEventDispatcherWin32_Internal_Widget",
}


def list_top_windows(pid: int, *, visible_only: bool = True) -> list[WindowInfo]:
    ensure_win32()
    found: list[WindowInfo] = []

    def visit(hwnd: int, _: Any) -> None:
        try:
            _, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
            if owner_pid != pid:
                return
            if not win32gui.IsWindowVisible(hwnd):
                return
            cls = win32gui.GetClassName(hwnd)
            if cls.startswith("QEventDispatcherWin32_Internal_Widget"):
                return
            if cls in _IGNORED_CLASSES or cls.startswith("GDI+"):
                return
            # Proteus 8.9 hosts its New Project wizard and Pick Devices in Qt
            # top-level windows (class "QWidget" / "Qt...QWindowIcon") in the
            # same PDS.EXE process.  They are visible, owned windows but have
            # neither a native menu nor a #32770 class.  Include them.
            if (cls.startswith("LX_APPLN") or cls == "#32770" or is_qt_class(cls)
                    or win32gui.GetMenu(hwnd)):
                found.append(_window_info(hwnd))
        except (win32gui.error, OSError):
            return

    win32gui.EnumWindows(visit, None)
    return found


def list_main_windows(pid: int) -> list[WindowInfo]:
    """Visible top-level Proteus document windows (they own the application menu)."""
    return [
        window for window in list_top_windows(pid)
        if window.has_menu and window.cls.startswith("LX_APPLN")
    ]


def list_dialogs(pid: int) -> list[WindowInfo]:
    return [window for window in list_top_windows(pid) if is_dialog_window(window)]


def window_info(hwnd: int) -> WindowInfo:
    ensure_win32()
    return _window_info(hwnd)


def window_exists(hwnd: int) -> bool:
    ensure_win32()
    return bool(win32gui.IsWindow(hwnd))


def is_visible(hwnd: int) -> bool:
    return bool(win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))


def get_foreground_window() -> int:
    ensure_win32()
    return int(_user32.GetForegroundWindow() or 0)


def root_window(hwnd: int) -> int:
    ensure_win32()
    return int(_user32.GetAncestor(hwnd, GA_ROOT) or hwnd)


def foreground_root() -> int:
    ensure_win32()
    return root_window(get_foreground_window())


def get_window_text(hwnd: int) -> str:
    ensure_win32()
    try:
        return win32gui.GetWindowText(hwnd)
    except win32gui.error:
        return ""


def _message_text(hwnd: int, *, maximum: int = 8192) -> str:
    """Request control text with WM_GETTEXT so cross-process edit controls work."""
    ensure_win32()
    buffer = ctypes.create_unicode_buffer(maximum)
    result = ctypes.c_size_t()
    ok = _user32.SendMessageTimeoutW(
        hwnd, WM_GETTEXT, maximum, ctypes.addressof(buffer),
        SMTO_ABORTIFHUNG | SMTO_BLOCK, 1000, ctypes.byref(result),
    )
    if ok:
        return buffer.value
    return get_window_text(hwnd)


def set_window_text(hwnd: int, text: str, *, timeout_ms: int = 2000) -> bool:
    ensure_win32()
    buffer = ctypes.create_unicode_buffer(text)
    result = ctypes.c_size_t()
    ok = _user32.SendMessageTimeoutW(
        hwnd, WM_SETTEXT, 0, ctypes.addressof(buffer),
        SMTO_ABORTIFHUNG | SMTO_BLOCK, timeout_ms, ctypes.byref(result),
    )
    return bool(ok)


def iter_descendants(root: int) -> list[int]:
    ensure_win32()
    found: list[int] = []

    def visit(child: int, _: Any) -> None:
        found.append(int(child))

    try:
        win32gui.EnumChildWindows(root, visit, None)
    except win32gui.error:
        pass
    return found


def dialog_labels(hwnd: int, pid: int) -> list[str]:
    """Read only visible static labels belonging to this process, never edit fields."""
    labels = []
    for child in iter_descendants(hwnd):
        try:
            if (win32process.GetWindowThreadProcessId(child)[1] == pid
                    and win32gui.GetClassName(child) == "Static" and is_visible(child)):
                text = _message_text(child, maximum=512).strip()
                if text:
                    labels.append(text)
        except (win32gui.error, OSError):
            continue  # The startup dialog can disappear during enumeration.
        if len(labels) == 6:
            break
    return labels


def _control_info(hwnd: int, *, checked: int | None = None) -> ControlInfo:
    rect = win32gui.GetWindowRect(hwnd)
    cls = win32gui.GetClassName(hwnd)
    text = _message_text(hwnd) if cls in ("Edit", "Static", "Button", "ComboBox") else get_window_text(hwnd)
    return ControlInfo(
        hwnd=int(hwnd),
        cid=int(win32gui.GetDlgCtrlID(hwnd)),
        cls=cls,
        text=text,
        rect=Rect.from_win32(rect),
        visible=bool(win32gui.IsWindowVisible(hwnd)),
        enabled=bool(win32gui.IsWindowEnabled(hwnd)),
        style=int(win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)),
        checked=checked,
    )


def list_controls(root: int, *, visible_only: bool = False) -> list[ControlInfo]:
    ensure_win32()
    result: list[ControlInfo] = []
    for hwnd in iter_descendants(root):
        try:
            if visible_only and not win32gui.IsWindowVisible(hwnd):
                continue
            info = _control_info(hwnd)
            if info.cls == "Button":
                try:
                    info = ControlInfo(**{**info.__dict__, "checked": int(win32gui.SendMessage(hwnd, BM_GETCHECK, 0, 0))})
                except win32gui.error:
                    pass
            if info.visible or not visible_only:
                result.append(info)
        except (win32gui.error, OSError):
            continue
    return result


def find_descendant(root: int, *, cls: str | None = None, cid: int | None = None,
                    text_contains: str | None = None, visible: bool | None = None,
                    enabled: bool | None = None) -> int | None:
    for hwnd in iter_descendants(root):
        try:
            if cls is not None and win32gui.GetClassName(hwnd) != cls:
                continue
            if cid is not None and win32gui.GetDlgCtrlID(hwnd) != cid:
                continue
            if visible is not None and bool(win32gui.IsWindowVisible(hwnd)) != visible:
                continue
            if enabled is not None and bool(win32gui.IsWindowEnabled(hwnd)) != enabled:
                continue
            if text_contains is not None and text_contains not in _message_text(hwnd):
                continue
            return int(hwnd)
        except (win32gui.error, OSError):
            continue
    return None


def find_child_button(root: int, cid: int) -> int | None:
    return find_descendant(root, cls="Button", cid=cid, visible=True, enabled=True)


def find_file_dialog_edit(dialog_hwnd: int) -> int | None:
    """Return the filename Edit inside the classic Windows file dialog."""
    return find_descendant(dialog_hwnd, cls="Edit", cid=1148)


def click_window_message(hwnd: int) -> bool:
    """Post BM_CLICK without moving the physical mouse (for native controls)."""
    ensure_win32()
    return bool(_user32.PostMessageW(hwnd, BM_CLICK, 0, 0))


def post_command(hwnd: int, command_id: int) -> bool:
    ensure_win32()
    return bool(_user32.PostMessageW(hwnd, WM_COMMAND, int(command_id) & 0xFFFF, 0))


def post_close(hwnd: int) -> bool:
    ensure_win32()
    return bool(_user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))


def get_check(hwnd: int) -> int:
    ensure_win32()
    return int(win32gui.SendMessage(hwnd, BM_GETCHECK, 0, 0))


def _menu_state(menu: int, position: int) -> int:
    try:
        return int(win32gui.GetMenuState(menu, position, win32con.MF_BYPOSITION))
    except win32gui.error:
        return -1


def _win_menu_text(menu: int, position: int) -> str:
    """GetMenuStringW through ctypes (pywin32 does not wrap it)."""
    ensure_win32()
    buffer = ctypes.create_unicode_buffer(512)
    # GetMenuStringW is exported by user32.  Set prototypes once per call site.
    getter = _user32.GetMenuStringW
    getter.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int, wintypes.UINT]
    getter.restype = ctypes.c_int
    getter(menu, position, buffer, 512, win32con.MF_BYPOSITION)
    return buffer.value


def _clean_menu_label(raw: str) -> tuple[str, str]:
    raw = raw.replace("&", "")
    head = raw.split("\t", 1)[0].strip()
    return head, raw.strip()


def list_menu_items(hwnd: int) -> list[MenuEntry]:
    """Return leaf native menu commands with stable numeric IDs and paths."""
    ensure_win32()
    result: list[MenuEntry] = []
    menu = win32gui.GetMenu(hwnd)
    if not menu:
        return result

    def walk(submenu: int, prefix: str, depth: int) -> None:
        try:
            count = win32gui.GetMenuItemCount(submenu)
        except win32gui.error:
            return
        for position in range(count):
            raw = _win_menu_text(submenu, position).strip()
            label, _ = _clean_menu_label(raw)
            if not label:
                continue
            state = _menu_state(submenu, position)
            if state == -1:
                continue
            sub = win32gui.GetSubMenu(submenu, position)
            enabled = not bool(state & (win32con.MF_GRAYED | win32con.MF_DISABLED))
            checked = bool(state & win32con.MF_CHECKED)
            path = f"{prefix}/{label}" if prefix else label
            if sub:
                walk(sub, path, depth + 1)
            else:
                command_id = int(win32gui.GetMenuItemID(submenu, position))
                if command_id > 0:
                    result.append(MenuEntry(path=path, label=label, command_id=command_id,
                                            enabled=enabled, checked=checked, depth=depth))

    walk(menu, "", 0)
    return result


def find_menu_command(hwnd: int, command_id: int) -> list[MenuEntry]:
    return [entry for entry in list_menu_items(hwnd) if entry.command_id == command_id]


def refresh_debug_menu(hwnd: int) -> bool:
    return _refresh_popup(hwnd, {560, 565, 566, 567})


def refresh_graph_menu(hwnd: int) -> bool:
    return _refresh_popup(hwnd, {83, 86})


def _refresh_popup(hwnd: int, commands: set[int]) -> bool:
    """Ask Proteus to update one native popup without posting an action."""
    if not IS_WINDOWS:
        return False
    ensure_win32()
    try:
        menu = win32gui.GetMenu(hwnd)
        for pos in range(win32gui.GetMenuItemCount(menu)):
            popup = win32gui.GetSubMenu(menu, pos)
            if not popup:
                continue
            ids = {win32gui.GetMenuItemID(popup, i) for i in range(win32gui.GetMenuItemCount(popup))}
            if commands <= ids:
                result = ctypes.c_size_t()
                return bool(_user32.SendMessageTimeoutW(
                    hwnd, 0x0117, popup, pos, SMTO_ABORTIFHUNG | SMTO_BLOCK, 250, ctypes.byref(result)))
    except (win32gui.error, OSError):
        pass
    return False


def read_simulation_menu(hwnd: int) -> dict[str, Any]:
    """Read the 8.9 SP2 Debug-menu enable flags used for state hints."""
    ids = {"run": 560, "run_no_break": 561, "run_timed": 562, "begin": 563,
           "pause": 565, "stop": 566, "step": 567, "undo": 336,
           "ascii_import": 56, "netlist": 59}
    found: dict[int, list[MenuEntry]] = {}
    for entry in list_menu_items(hwnd):
        if entry.command_id in ids.values():
            found.setdefault(entry.command_id, []).append(entry)
    flags: dict[str, bool | None] = {}
    for name, command_id in ids.items():
        entries = found.get(command_id, [])
        flags[name] = any(entry.enabled for entry in entries) if entries else None
    return {"command_ids": ids, "enabled": flags}


def wait_until(predicate, timeout: float, interval: float = 0.08):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return predicate() if last is None else last


def _set_topmost(hwnd: int) -> None:
    ensure_win32()
    flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    # Toggling is intentional: some drivers ignore a redundant topmost request
    # when another topmost window is already in the band.
    _user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    if not _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags):
        raise WinApiError(f"SetWindowPos(TOPMOST) failed for window {hwnd}")


def is_topmost(hwnd: int) -> bool:
    ensure_win32()
    return bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)


def clear_topmost(hwnd: int) -> None:
    ensure_win32()
    try:
        _user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
    except Exception:
        pass


def _cursor_point() -> tuple[int, int]:
    ensure_win32()
    return win32gui.GetCursorPos()


def _move_cursor(x: int, y: int) -> None:
    # pywin32's wrapper returns None even on success; use the BOOL API directly.
    if not _user32.SetCursorPos(int(x), int(y)):
        raise WinApiError("SetCursorPos failed")


def move_pointer(x: int, y: int, *, settle_s: float = 0.0) -> tuple[int, int]:
    """Move the real pointer (physical pixels), optionally dwell, and verify position."""
    ensure_win32()
    _move_cursor(x, y)
    if settle_s > 0:
        time.sleep(settle_s)
    actual = _cursor_point()
    if actual != (int(x), int(y)):
        raise WinApiError(f"Cursor ended at {actual} instead of ({x}, {y})")
    return actual


def submit_mouse_click(x: int, y: int, *, button: str = "left", count: int = 1,
                       dwell_s: float = 0.0) -> None:
    """Physical mouse click after the caller has made the window topmost.

    ``dwell_s`` first moves the real pointer and waits, allowing Qt/Proteus to
    process the resulting WM_MOUSEMOVE/hover before the button goes down.
    """
    ensure_win32()
    _move_cursor(x, y)
    if dwell_s > 0:
        time.sleep(dwell_s)
    down, up = (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if button == "left" else (
        MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    )
    for _ in range(count):
        win32api.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.055)
        win32api.mouse_event(up, 0, 0, 0, 0)
        if count > 1:
            time.sleep(0.09)


def point_root_window(x: int, y: int) -> int:
    ensure_win32()
    point = globals()["_POINT"](int(x), int(y))
    child = _user32.WindowFromPoint(point)
    return root_window(int(child)) if child else 0


def _titlebar_point(info: WindowInfo) -> tuple[int, int] | None:
    """A safe point on the caption, computed from the non-client area."""
    try:
        client_origin = win32gui.ClientToScreen(info.hwnd, (0, 0))
    except win32gui.error:
        return None
    title_height = client_origin[1] - info.rect.top
    if title_height < 8:
        # Qt top-level dialogs (Pick Devices, New Project wizard) draw their own
        # title area inside the client region.  Clicking the top-centre strip is
        # a safe activation gesture when the standard non-client caption is absent.
        if is_qt_class(info.cls) and info.rect.width >= 160 and info.rect.height >= 80:
            return info.rect.left + info.rect.width // 2, info.rect.top + max(8, min(18, info.rect.height // 12))
        return None
    x = info.rect.left + min(max(60, info.rect.width // 4), max(60, info.rect.width - 140))
    y = info.rect.top + title_height // 2
    return x, y


def activate_window(hwnd: int) -> WindowInfo:
    """Make ``hwnd`` topmost/foreground, using a caption click only if required.

    Windows blocks SetForegroundWindow from a background process.  A real click
    on the caption is the reliable way to hand focus to Proteus.  It does not
    alter the schematic.  The window is left topmost while the MCP controls it.
    """
    ensure_win32()
    info = window_info(hwnd)
    if not info.visible:
        raise WinApiError("Target window is not visible")
    if info.iconic:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.15)
        info = window_info(hwnd)
    _set_topmost(hwnd)
    _user32.SetForegroundWindow(hwnd)
    _user32.BringWindowToTop(hwnd)
    if foreground_root() != hwnd:
        point = _titlebar_point(info)
        if point is None:
            raise WinApiError("Could not focus the target window; it has no clickable caption")
        current = _cursor_point()
        try:
            submit_mouse_click(*point)
            time.sleep(0.2)
        finally:
            try:
                if point_root_window(*point) == hwnd:
                    _move_cursor(*current)
            except Exception:
                pass
    if foreground_root() != hwnd:
        time.sleep(0.15)
    if foreground_root() != hwnd:
        current = get_foreground_window()
        raise WinApiError(
            f"Could not make window {hwnd} foreground (foreground is {current}); "
            "unlock the desktop and avoid competing input"
        )
    return window_info(hwnd)


def read_foreground_window() -> WindowInfo | None:
    ensure_win32()
    hwnd = get_foreground_window()
    if not hwnd or not window_exists(hwnd):
        return None
    try:
        return window_info(root_window(hwnd))
    except WinApiError:
        return None


# PrintWindow is synchronous and can block in a stalled GUI. Allow at most
# one outstanding pane request even if the client keeps polling.
_pane_lock = threading.Lock()


def _animation_child(hwnd: int, pid: int) -> int:
    if win32gui.IsIconic(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
        raise WinApiError("animation target minimized or changed")
    matches = []
    for child in iter_descendants(hwnd):
        if (win32gui.GetDlgCtrlID(child) != 3 or not win32gui.IsWindowVisible(child)
                or win32gui.GetClassName(child) != "LX_APPLN_NoDC"):
            continue
        parent = win32gui.GetParent(child)
        if (win32gui.GetClassName(parent) == "ReBarWindow32" and win32gui.GetDlgCtrlID(parent) == 1
                and win32process.GetWindowThreadProcessId(child)[1] == pid):
            matches.append(child)
    if len(matches) != 1:
        raise WinApiError("missing or ambiguous animation status pane")
    return matches[0]


def capture_animation_pane(hwnd: int, pid: int, *, timeout: float = 0.35) -> "Image.Image":
    """Read only the owned status pane, without activating or restoring any window."""
    ensure_win32()
    if not _pane_lock.acquire(blocking=False):
        raise WinApiError("animation pane busy")
    result = []

    def capture():
        try:
            child = _animation_child(hwnd, pid)
            frame = capture_window(child, passive=True)
            if _animation_child(hwnd, pid) != child:
                raise WinApiError("animation pane changed during capture")
            result.append(frame)
        except Exception as exc:
            result.append(WinApiError(str(exc)))
        finally:
            _pane_lock.release()

    worker = threading.Thread(target=capture, daemon=True, name="proteus-animation-pane")
    try:
        worker.start()
    except RuntimeError:
        _pane_lock.release()
        raise
    worker.join(timeout)
    if worker.is_alive() or not result:
        raise WinApiError("animation pane timeout")
    if isinstance(result[0], WinApiError):
        raise result[0]
    return result[0]


def capture_window(hwnd: int, *, passive: bool = False) -> "Image.Image":
    """Capture a window (including decorations) with PrintWindow, screen fallback."""
    ensure_win32()
    info = window_info(hwnd)
    if not info.visible:
        raise WinApiError("Target window is not visible; restore it before capture")
    if info.iconic:
        if passive:
            raise WinApiError("Cannot passively capture a minimized window")
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.2)
        info = window_info(hwnd)
    width, height = info.rect.width, info.rect.height
    if width <= 0 or height <= 0:
        raise WinApiError("Target window has an empty rectangle")
    if width * height > 40_000_000:
        raise WinApiError("Target window is too large to capture safely")
    hwnd_dc = 0
    mfc_dc = None
    bitmap = None
    image = None
    try:
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        memory_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        memory_dc.SelectObject(bitmap)
        ok = int(_user32.PrintWindow(hwnd, memory_dc.GetSafeHdc(), PW_RENDERFULLCONTENT))
        if ok:
            bits = bitmap.GetBitmapBits(True)
            image = Image.frombuffer("RGB", (width, height), bits, "raw", "BGRX", 0, 1).copy()
        try:
            memory_dc.DeleteDC()
        except Exception:
            pass
        if image is not None and image.getbbox() is not None:
            return image
    except (win32gui.error, OSError):
        image = None
    finally:
        if bitmap is not None:
            try:
                win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
        if mfc_dc is not None:
            try:
                mfc_dc.DeleteDC()
            except Exception:
                pass
        if hwnd_dc:
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass
    if passive:
        raise WinApiError("No passive PrintWindow image")
    # Some display drivers return a black PrintWindow result.  Fall back to the
    # physical screen only after bringing the window to the top.
    try:
        _set_topmost(hwnd)
        image = ImageGrab.grab(bbox=(info.rect.left, info.rect.top, info.rect.right, info.rect.bottom),
                               all_screens=True)
        return image.convert("RGB")
    except Exception as exc:
        raise WinApiError(f"Window capture failed (PrintWindow and screen fallback): {exc}") from exc


def dwm_frame_bounds(hwnd: int) -> Rect | None:
    """Visible DWM frame bounds (usually smaller than GetWindowRect by invisible resize borders)."""
    ensure_win32()
    try:
        rect = wintypes.RECT()
        hr = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute(
            wintypes.HWND(hwnd), wintypes.DWORD(9), ctypes.byref(rect), wintypes.DWORD(ctypes.sizeof(rect))
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return Rect(rect.left, rect.top, rect.right, rect.bottom)
    except (OSError, AttributeError, ValueError):
        pass
    return None


def resolve_scope_window(pid: int, main_hwnd: int, scope: str) -> WindowInfo:
    """Resolve main/dialog/active scope for inspect and screenshot."""
    main = window_info(main_hwnd)
    if scope == "main":
        return main
    dialogs = list_dialogs(pid)
    if scope == "dialog":
        if not dialogs:
            raise WinApiError("No visible native or Qt dialog belongs to the target Proteus process")
        enabled = [dialog for dialog in dialogs if dialog.enabled]
        return (enabled or dialogs)[0]
    if scope == "active":
        foreground = get_foreground_window()
        if foreground:
            root = root_window(foreground)
            try:
                info = window_info(root)
                if info.pid == pid and info.visible:
                    return info
            except WinApiError:
                pass
        if dialogs:
            enabled = [dialog for dialog in dialogs if dialog.enabled]
            return (enabled or dialogs)[0]
        return main
    raise ValueError("scope must be one of: main, dialog, active")


def key_virtual_code(key: str) -> tuple[int, bool]:
    """Translate a documented key name to (virtual-key, extended flag)."""
    named = {
        "backspace": (0x08, False), "tab": (0x09, False), "enter": (0x0D, False),
        "shift": (0x10, False), "ctrl": (0x11, False), "alt": (0x12, False),
        "pause": (0x13, False), "capslock": (0x14, False), "esc": (0x1B, False),
        "space": (0x20, False), "pageup": (0x21, True), "pagedown": (0x22, True),
        "end": (0x23, True), "home": (0x24, True), "left": (0x25, True),
        "up": (0x26, True), "right": (0x27, True), "down": (0x28, True),
        "insert": (0x2D, True), "delete": (0x2E, True), "win": (0x5B, False),
        "numlock": (0x90, True), "scrolllock": (0x91, False),
        "printscreen": (0x2C, True),
    }
    aliases = {"return": "enter", "escape": "esc", "del": "delete", "ins": "insert",
               "control": "ctrl", "pgup": "pageup", "pgdn": "pagedown", "windows": "win"}
    lower = key.lower()
    lower = aliases.get(lower, lower)
    if lower in named:
        return named[lower]
    if len(lower) >= 2 and lower[0] == "f" and lower[1:].isdigit():
        number = int(lower[1:])
        if 1 <= number <= 24:
            return 0x70 + number - 1, False
    if len(lower) == 1 and lower.isalpha():
        return ord(lower.upper()), False
    if len(lower) == 1 and lower.isdigit():
        return ord(lower), False
    punctuation = {"+": 0xBB, "-": 0xBD, ",": 0xBC, ".": 0xBE, "/": 0xBF, ";": 0xBA,
                   "'": 0xDE, "[": 0xDB, "]": 0xDD, "\\": 0xDC, "`": 0xC0}
    if lower in punctuation:
        return punctuation[lower], False
    raise ValueError(f"Unsupported key name: {key!r}")


def parse_key_combo(key: str, modifiers: Iterable[str] | None = None) -> tuple[str, list[str]]:
    """Parse ``ctrl+shift+s`` style combinations plus extra modifiers."""
    pieces = [piece.strip() for piece in str(key).split("+")]
    if len(pieces) == 1:
        base = pieces[0]
        extra: list[str] = []
    else:
        base = pieces[-1] or "+"
        extra = [piece for piece in pieces[:-1] if piece]
    # Allow a literal plus to be represented as a single token or 'ctrl++'.
    if key.strip() == "+":
        base, extra = "+", []
    mods = [m.strip().lower() for m in (list(extra) + list(modifiers or [])) if m and m.strip()]
    aliases = {"control": "ctrl", "windows": "win", "escape": "esc"}
    normalized: list[str] = []
    for mod in mods:
        mod = aliases.get(mod, mod)
        if mod not in ("ctrl", "alt", "shift", "win"):
            raise ValueError(f"Unsupported modifier: {mod!r}")
        if mod not in normalized:
            normalized.append(mod)
    return base.lower(), normalized


def press_key_combo(key: str, modifiers: Iterable[str] | None = None) -> dict[str, Any]:
    ensure_win32()
    base, mods = parse_key_combo(key, modifiers)
    vk, extended = key_virtual_code(base if base != "+" else "+")
    modifier_vks = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B}
    pressed: list[int] = []
    flags_down = KEYEVENTF_EXTENDEDKEY if extended else 0
    try:
        for mod in mods:
            mod_vk = modifier_vks[mod]
            win32api.keybd_event(mod_vk, 0, KEYEVENTF_EXTENDEDKEY if mod in ("win",) else 0, 0)
            pressed.append(mod_vk)
        win32api.keybd_event(vk, 0, flags_down, 0)
        time.sleep(0.03)
        win32api.keybd_event(vk, 0, flags_down | KEYEVENTF_KEYUP, 0)
        return {"key": base, "virtual_key": vk, "modifiers": mods}
    finally:
        for mod_vk in reversed(pressed):
            win32api.keybd_event(mod_vk, 0,
                                 KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if mod_vk == 0x5B else 0), 0)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def type_unicode_text(text: str, *, interval_s: float = 0.006) -> int:
    """Type literal Unicode text with SendInput's KEYEVENTF_UNICODE path."""
    ensure_win32()
    if not text:
        return 0
    if len(text) > 4000:
        raise ValueError("Text is too long for one type call (maximum 4000 characters)")
    user32 = _user32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    encoded = text.encode("utf-16-le")
    units = [int.from_bytes(encoded[i:i + 2], "little") for i in range(0, len(encoded), 2)]
    count = 0
    for unit in units:
        if unit == 0x000A:  # newline: a normal Enter keystroke
            press_key_combo("enter")
            count += 1
            continue
        if unit == 0x0009:
            press_key_combo("tab")
            count += 1
            continue
        key_down = _INPUT(type=1)
        key_down.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE, 0, None)
        sent = user32.SendInput(1, ctypes.byref(key_down), ctypes.sizeof(_INPUT))
        key_up = _INPUT(type=1)
        key_up.ki = _KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
        sent_up = user32.SendInput(1, ctypes.byref(key_up), ctypes.sizeof(_INPUT))
        if sent != 1 or sent_up != 1:
            raise WinApiError("SendInput(KEYEVENTF_UNICODE) was blocked")
        count += 1
        if interval_s:
            time.sleep(interval_s)
    return count


def set_clipboard_text(text: str) -> None:
    """Put literal Unicode text on the Windows clipboard (used for Qt path fields)."""
    import win32clipboard

    ensure_win32()
    opened = False
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            opened = True
            break
        except Exception:
            time.sleep(0.05)
    if not opened:
        raise WinApiError("Could not open the Windows clipboard")
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


def close_window(hwnd: int) -> None:
    ensure_win32()
    post_close(hwnd)


def list_window_info_dicts(pid: int) -> list[dict[str, Any]]:
    return [info.to_dict() for info in list_top_windows(pid)]
