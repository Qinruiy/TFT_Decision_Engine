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


def _tft_pids():
    # Enumerate process names without opening the game process.
    class Entry(ctypes.Structure):
        _fields_ = [(key, wintypes.DWORD) for key in ('size', 'usage', 'pid')] + [
            ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
            ('parent', wintypes.DWORD), ('priority', wintypes.LONG), ('flags', wintypes.DWORD),
            ('exe', wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL('kernel32')
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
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


def windows() -> list[Window]:
    user = ctypes.windll.user32
    result = []
    game_pids = _tft_pids() if os.getenv('TDE_TW') == '1' else set()
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def visit(handle, _):
        length = user.GetWindowTextLengthW(handle)
        if length and user.IsWindowVisible(handle):
            buffer = ctypes.create_unicode_buffer(length + 1)
            user.GetWindowTextW(handle, buffer, len(buffer))
            rect = wintypes.RECT()
            user.GetClientRect(handle, ctypes.byref(rect))
            if rect.right >= 800 and rect.bottom >= 500:
                pid = wintypes.DWORD()
                if game_pids:
                    user.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(pid))
                result.append(Window(int(handle), buffer.value, rect.right, rect.bottom, pid.value in game_pids))
        return True

    user.EnumWindows(visit, 0)
    return sorted(result, key=lambda window: (not window.standalone, not any(word in window.title.lower() for word in ("league", "云顶", "teamfight", "tft")), window.title))


def foreground_handle():
    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wintypes.HWND
    return user.GetForegroundWindow()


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
    user = ctypes.windll.user32
    return bool(user.IsWindow(wintypes.HWND(window.handle)))


def is_foreground(window: Window) -> bool:
    user = ctypes.windll.user32
    return foreground_handle() == window.handle and not user.IsIconic(wintypes.HWND(window.handle))


def activate(window: Window):
    """Called only after an explicit capture-button click, never by a timer."""
    user = ctypes.windll.user32
    handle = wintypes.HWND(window.handle)
    if not user.IsWindow(handle):
        raise ValueError("所选窗口已关闭，请刷新窗口列表")
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    if user.IsIconic(handle):
        user.ShowWindow(handle, 9)  # SW_RESTORE
    user.SetForegroundWindow(handle)


def _visible_capture(window: Window, width: int, height: int) -> Image.Image:
    user = ctypes.windll.user32
    if not is_foreground(window):
        from .hotkeys import CAPTURE_HOTKEY
        raise ValueError(f"采集已暂停：请切回所选游戏窗口，按 {CAPTURE_HOTKEY} 截图")
    point = wintypes.POINT(0, 0)
    if not user.ClientToScreen(wintypes.HWND(window.handle), ctypes.byref(point)):
        raise ValueError("无法定位游戏画面，请刷新窗口列表后重试")
    # Wait for our compact advice window to finish hiding before reading pixels.
    try:
        ctypes.windll.dwmapi.DwmFlush()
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
    user = ctypes.windll.user32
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
            if (ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(bounds), ctypes.sizeof(bounds))
                    or not ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(origin))):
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
        if not ctypes.windll.user32.GetClientRect(wintypes.HWND(window.handle), ctypes.byref(rect)):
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
    user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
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
    user.GetDC.restype = wintypes.HDC
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi.SelectObject.restype = wintypes.HGDIOBJ
    gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    user.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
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
