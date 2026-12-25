"""Win32 client-area capture. No game process memory is accessed."""
import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

from PIL import Image, ImageGrab, ImageStat
from . import diagnostics as debug


@dataclass
class Window:
    handle: int
    title: str
    width: int
    height: int
    standalone: bool = False
    class_name: str = ""


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_USER32_SPECS = {
    'EnumWindows': ([_WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
    'GetWindowTextLengthW': ([wintypes.HWND], ctypes.c_int),
    'GetWindowTextW': ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
    'GetClassNameW': ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
    'IsWindowVisible': ([wintypes.HWND], wintypes.BOOL),
    'GetClientRect': ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
    'GetWindowRect': ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
    'GetWindowThreadProcessId': ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
    'GetForegroundWindow': ([], wintypes.HWND),
    'IsWindow': ([wintypes.HWND], wintypes.BOOL),
    'IsIconic': ([wintypes.HWND], wintypes.BOOL),
    'ClientToScreen': ([wintypes.HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
    'ShowWindow': ([wintypes.HWND, ctypes.c_int], wintypes.BOOL),
    'SetForegroundWindow': ([wintypes.HWND], wintypes.BOOL),
    'GetDC': ([wintypes.HWND], wintypes.HDC),
    'ReleaseDC': ([wintypes.HWND, wintypes.HDC], ctypes.c_int),
    'PrintWindow': ([wintypes.HWND, wintypes.HDC, wintypes.UINT], wintypes.BOOL),
}
_DWMAPI_SPECS = {
    'DwmFlush': ([], ctypes.c_long),
    'DwmGetWindowAttribute': ([wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD], ctypes.c_long),
}
_GDI32_SPECS = {
    'CreateCompatibleDC': ([wintypes.HDC], wintypes.HDC),
    'CreateCompatibleBitmap': ([wintypes.HDC, ctypes.c_int, ctypes.c_int], wintypes.HBITMAP),
    'SelectObject': ([wintypes.HDC, wintypes.HGDIOBJ], wintypes.HGDIOBJ),
    'DeleteObject': ([wintypes.HGDIOBJ], wintypes.BOOL),
    'DeleteDC': ([wintypes.HDC], wintypes.BOOL),
    'GetDIBits': ([wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT], ctypes.c_int),
}
_KERNEL_SPECS = {
    'CreateToolhelp32Snapshot': ([wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
    'Process32FirstW': ([wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL),
    'Process32NextW': ([wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL),
    'CloseHandle': ([wintypes.HANDLE], wintypes.BOOL),
}


def _configure_api(dll, specs):
    """Apply 64-bit-safe Win32 signatures without failing on lightweight test doubles."""
    for name, (argtypes, restype) in specs.items():
        fn = getattr(dll, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except (AttributeError, TypeError):
            pass


def _user32():
    user = ctypes.windll.user32
    _configure_api(user, _USER32_SPECS)
    return user


def _dwmapi():
    dwm = ctypes.windll.dwmapi
    _configure_api(dwm, _DWMAPI_SPECS)
    return dwm


def _hwnd_value(handle):
    value = getattr(handle, 'value', handle)
    if value is None:
        return 0
    return int(value)


def _tft_pids():
    # Enumerate process names without opening the game process.
    class Entry(ctypes.Structure):
        _fields_ = [(key, wintypes.DWORD) for key in ('size', 'usage', 'pid')] + [
            ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
            ('parent', wintypes.DWORD), ('priority', wintypes.LONG), ('flags', wintypes.DWORD),
            ('exe', wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _configure_api(kernel, _KERNEL_SPECS)
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    pids = set()
    if snapshot == ctypes.c_void_p(-1).value:
        return pids
    handle = wintypes.HANDLE(snapshot)
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        valid = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while valid:
            if entry.exe.casefold() in ('tftclient-win64-shipping.exe', 'tftclient.exe'):
                pids.add(entry.pid)
            valid = kernel.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(handle)
    return pids


_NON_GAME_CLASSES = frozenset({
    "Chrome_WidgetWin_0",
    "Chrome_WidgetWin_1",
    "MozillaWindowClass",
    "ApplicationFrameWindow",
    "CabinetWClass",
    "ConsoleWindowClass",
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "Notepad",
    "TXGuiFoundation",
    "WeChatMainWndForPC",
})
_GAME_WINDOW_CLASSES = frozenset({"RiotWindowClass", "UnrealWindow"})
_NON_GAME_TITLE_MARKERS = (
    "google chrome",
    "microsoft edge",
    "mozilla firefox",
    "bilibili",
    "哔哩哔哩",
    "github",
    "visual studio code",
    " - chrome",
    " - edge",
    " - firefox",
    "tft_decision_engine",
    "云顶决策助手",
)


def is_likely_game_window(window: Window) -> bool:
    """Return True when window looks like a real TFT/LoL game client, never a browser/IDE/chat app."""
    if window is None:
        return False
    cls = str(getattr(window, "class_name", "") or "").strip()
    if cls in _NON_GAME_CLASSES or cls.startswith("Qt"):
        return False
    title_low = str(getattr(window, "title", "") or "").strip().casefold()
    if not title_low:
        return False
    if any(marker in title_low for marker in _NON_GAME_TITLE_MARKERS):
        return False
    if cls in _GAME_WINDOW_CLASSES:
        return True
    return (
        title_low == "tft"
        or title_low == "league of legends (tm) client"
        or "teamfight tactics" in title_low
        or "云顶之弈" in title_low
        or "聯盟戰棋" in title_low
    )


def game_window_priority(window: Window) -> tuple[int, int, str]:
    """Lower tuple sorts first: real Riot/Unreal game windows > exact TFT title > other windows."""
    likely = is_likely_game_window(window)
    cls = str(getattr(window, "class_name", "") or "").strip()
    title_low = str(getattr(window, "title", "") or "").strip().casefold()
    if likely and cls in _GAME_WINDOW_CLASSES:
        rank = 0
    elif likely and (title_low == "tft" or title_low == "league of legends (tm) client"):
        rank = 1
    elif likely:
        rank = 2
    else:
        rank = 3
    return (rank, 0 if any(w in title_low for w in ("league", "云顶", "聯盟", "teamfight", "tft")) else 1, window.title)


def windows() -> list[Window]:
    user = _user32()
    result = []
    game_pids = _tft_pids() if os.getenv('TDE_TW') == '1' else set()

    @_WNDENUMPROC
    def visit(handle, _):
        hwnd_value = _hwnd_value(handle)
        if not hwnd_value:
            return True
        hwnd = wintypes.HWND(hwnd_value)
        length = user.GetWindowTextLengthW(hwnd)
        if length and user.IsWindowVisible(hwnd):
            buffer = ctypes.create_unicode_buffer(length + 1)
            user.GetWindowTextW(hwnd, buffer, len(buffer))
            cls_buf = ctypes.create_unicode_buffer(256)
            cls_len = user.GetClassNameW(hwnd, cls_buf, len(cls_buf))
            cls_name = cls_buf.value if cls_len else ""
            rect = wintypes.RECT()
            user.GetClientRect(hwnd, ctypes.byref(rect))
            if rect.right >= 800 and rect.bottom >= 500:
                pid = wintypes.DWORD()
                if game_pids:
                    user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                result.append(Window(hwnd_value, buffer.value, rect.right, rect.bottom,
                                     standalone=pid.value in game_pids, class_name=cls_name))
        return True

    user.EnumWindows(visit, 0)
    return sorted(result, key=lambda window: (not window.standalone, *game_window_priority(window)))


def foreground_handle():
    user = _user32()
    value = _hwnd_value(user.GetForegroundWindow())
    return value or None


def resolve_target(selected: Window, available: list[Window], foreground: int | None) -> Window | None:
    """Reattach only to the selected title; prefer its current foreground instance."""
    matches = [window for window in available if window.title.strip().casefold() == selected.title.strip().casefold()]
    if selected.standalone:
        matches = [window for window in available if window.standalone]
    active = next((window for window in matches if window.handle == foreground), None)
    current = next((window for window in matches if window.handle == selected.handle), None)
    return active or current or (matches[0] if len(matches) == 1 else None)


def is_alive(window: Window) -> bool:
    if window is None or not getattr(window, "handle", None):
        return False
    user = _user32()
    return bool(user.IsWindow(wintypes.HWND(window.handle)))


def is_foreground(window: Window) -> bool:
    user = _user32()
    return foreground_handle() == window.handle and not user.IsIconic(wintypes.HWND(window.handle))


def activate(window: Window):
    """Called only after an explicit capture-button click, never by a timer."""
    user = _user32()
    handle = wintypes.HWND(window.handle)
    if not user.IsWindow(handle):
        raise ValueError("所选窗口已关闭，请刷新窗口列表")
    if user.IsIconic(handle):
        user.ShowWindow(handle, 9)  # SW_RESTORE
    user.SetForegroundWindow(handle)


def _visible_capture(window: Window, width: int, height: int) -> Image.Image:
    user = _user32()
    if not is_foreground(window):
        from .hotkeys import CAPTURE_HOTKEY
        raise ValueError(f"采集已暂停：请切回所选游戏窗口，按 {CAPTURE_HOTKEY} 截图")
    point = wintypes.POINT(0, 0)
    if not user.ClientToScreen(wintypes.HWND(window.handle), ctypes.byref(point)):
        raise ValueError("无法定位游戏画面，请刷新窗口列表后重试")
    # Wait for our compact advice window to finish hiding before reading pixels.
    try:
        _dwmapi().DwmFlush()
    except (AttributeError, OSError):
        pass
    image = ImageGrab.grab(bbox=(point.x, point.y, point.x + width, point.y + height), all_screens=True)
    # A focus change during the grab can expose a different app in this rectangle.
    if not is_foreground(window):
        debug.record("capture.discarded", reason="foreground_changed_during_grab")
        raise ValueError("截图期间切出了游戏，已丢弃该画面；请在游戏前台重新采集")
    debug.record("capture.backend", backend="ImageGrab", size=list(image.size))
    return image


def capture_subrect(window: Window, rel_box: tuple[float, float, float, float]):
    """Fast foreground-only grab of a relative sub-rectangle (x0, y0, x1, y1). Returns (image, (w, h)) or (None, None)."""
    user = _user32()
    handle = wintypes.HWND(window.handle)
    if not user.IsWindow(handle) or user.IsIconic(handle) or not is_foreground(window):
        return None, None
    rect = wintypes.RECT()
    if not user.GetClientRect(handle, ctypes.byref(rect)) or rect.right <= 0 or rect.bottom <= 0:
        return None, None
    point = wintypes.POINT(0, 0)
    if not user.ClientToScreen(handle, ctypes.byref(point)):
        return None, None
    w, h = rect.right, rect.bottom
    rx0, ry0, rx1, ry1 = rel_box
    x0 = point.x + max(0, round(rx0 * w))
    y0 = point.y + max(0, round(ry0 * h))
    x1 = point.x + min(w, round(rx1 * w))
    y1 = point.y + min(h, round(ry1 * h))
    if x1 - x0 < 20 or y1 - y0 < 8:
        return None, None
    image = ImageGrab.grab(bbox=(x0, y0, x1, y1), all_screens=True)
    if not is_foreground(window):
        return None, None
    return image, (w, h)


class GameFrames:
    """Keep one WGC session across foreground scans. Copy only requested frames."""
    def __init__(self):
        self._lock = threading.Lock()
        self._session = None
        self._shutdown = False
        self.target = None
        self.last_request = 0.0

    def _open(self, window):
        from windows_capture import WindowsCapture
        source = WindowsCapture(window_hwnd=window.handle, cursor_capture=False)
        pending = self._pending = []
        closed = self._closed = threading.Event()

        @source.event
        def on_frame_arrived(frame, control):
            if not pending:
                return
            ready, result, x, y, w, h = pending.pop()
            try:
                if x >= 0 and y >= 0 and x + w <= frame.width and y + h <= frame.height:
                    pixels = frame.frame_buffer[y:y+h, x:x+w, :3]
                    result.append(Image.fromarray(pixels[:, :, ::-1].copy()))
            finally:
                ready.set()

        @source.event
        def on_closed():
            closed.set()
            if pending:
                pending.pop()[0].set()

        self._session = source.start_free_threaded()
        self.target = window

    def _stop(self):
        session, self._session = self._session, None
        self.target = None
        if session is not None:
            try:
                session.stop()
            except Exception as exc:
                debug.record('capture.stop_failed', error=str(exc))

    def close(self):
        with self._lock:
            self._stop()

    def shutdown(self):
        with self._lock:
            self._shutdown = True
            self._stop()

    def grab(self, window, width, height, *, offset=(0, 0)):
        with self._lock:
            if self._shutdown:
                raise ValueError('捕获服务已关闭')
            hwnd = wintypes.HWND(window.handle)
            bounds, origin = wintypes.RECT(), wintypes.POINT()
            if (_dwmapi().DwmGetWindowAttribute(hwnd, 9, ctypes.byref(bounds), ctypes.sizeof(bounds))
                    or not _user32().ClientToScreen(hwnd, ctypes.byref(origin))):
                raise ValueError('无法确定游戏窗口边界')
            if self.target != window or self._closed.is_set():
                self._stop()
                self._open(window)
            self.last_request = time.monotonic()
            ready, frames = threading.Event(), []
            self._pending.append((ready, frames, origin.x - bounds.left + offset[0],
                                  origin.y - bounds.top + offset[1], width, height))
            if not ready.wait(1.5) or not frames:
                self._stop()
                raise ValueError('未取得完整的游戏窗口，请恢复游戏窗口后重试')
            return frames[0]

    def foreground_strip(self, window, rel_box):
        """Use game pixels only: desktop capture includes the assistant's highlight borders."""
        if not is_foreground(window):
            return None, None
        rect = wintypes.RECT()
        if not _user32().GetClientRect(wintypes.HWND(window.handle), ctypes.byref(rect)):
            return None, None
        w, h = rect.right, rect.bottom
        x, y, right, bottom = (round(v * scale) for v, scale in zip(rel_box, (w, h, w, h)))
        if not (0 <= x < right <= w and 0 <= y < bottom <= h):
            return None, None
        strip = self.grab(window, right-x, bottom-y, offset=(x, y))
        return (strip, (w, h)) if is_foreground(window) else (None, None)

    def foreground_frame(self, window):
        if not is_foreground(window):
            raise ValueError('请切回游戏窗口')
        try:
            image = self.grab(window, window.width, window.height)
            debug.record('capture.backend', backend='WindowsCapture', size=list(image.size))
        except Exception as exc:
            if self._shutdown:
                raise
            debug.record('capture.backend_fallback', backend='ImageGrab', error=str(exc))
            return _visible_capture(window, window.width, window.height)
        if not is_foreground(window):
            self.close()
            raise ValueError('截图期间切出了游戏，已丢弃该画面')
        if isinstance(image, Image.Image):
            image.info['tde_window_capture'] = True
        return image


def _capture_standalone(window, width, height):
    frames = GameFrames()
    try:
        return frames.grab(window, width, height)
    finally:
        frames.close()


def capture(window: Window, foreground_only=False) -> Image.Image:
    user = _user32()
    gdi = ctypes.windll.gdi32
    _configure_api(gdi, _GDI32_SPECS)
    handle = wintypes.HWND(window.handle)
    if not user.IsWindow(handle) or user.IsIconic(handle):
        raise ValueError("游戏窗口已关闭或最小化，请恢复窗口后重新选择")
    rect = wintypes.RECT()
    user.GetClientRect(handle, ctypes.byref(rect))
    width, height = rect.right, rect.bottom
    if not width or not height:
        raise ValueError("窗口没有可捕获的画面")
    if foreground_only:
        return _visible_capture(window, width, height)
    if window.standalone:
        try:
            return _capture_standalone(window, width, height)
        except Exception as error:
            debug.record('capture.backend_fallback', backend='WindowsCapture', error=str(error))
    source = user.GetDC(handle)
    target = gdi.CreateCompatibleDC(source)
    bitmap = gdi.CreateCompatibleBitmap(source, width, height)
    previous = gdi.SelectObject(target, bitmap)
    try:
        ok = user.PrintWindow(handle, target, 3)
        header = ctypes.create_string_buffer(40)
        import struct
        header.raw = struct.pack("IiiHHIIiiII", 40, width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0)
        pixels = ctypes.create_string_buffer(width * height * 4)
        gdi.SelectObject(target, previous)
        read = gdi.GetDIBits(target, bitmap, 0, height, pixels, header, 0)
        if ok and read:
            image = Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")
            if sum(ImageStat.Stat(image.resize((32, 18))).mean) > 10:
                debug.record("capture.backend", backend="PrintWindow", size=[width, height])
                return image
        debug.record("capture.backend_fallback", backend="PrintWindow", ok=bool(ok), read=read)
    finally:
        gdi.SelectObject(target, previous)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(target)
        user.ReleaseDC(handle, source)
    return _visible_capture(window, width, height)
