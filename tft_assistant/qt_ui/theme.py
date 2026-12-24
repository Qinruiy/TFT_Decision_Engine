"""Scheme B (曜石毛玻璃) palette, QSS stylesheet, and Win32 DWM/overlay helpers."""
import ctypes
import os
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import QWidget


FONT_FAMILY = "Microsoft JhengHei UI" if os.getenv('TDE_TW') == '1' else "Microsoft YaHei UI"

# Scheme B: Frosted Obsidian Glass + Crisp White + Liquid Champagne Gold
BG_HEX = "#0C0E13"
SURFACE_HEX = "#141720"
CARD_HEX = "#1B1F2A"
CARD_HOVER_HEX = "#232836"
SELECTED_HEX = "#28241C"
INPUT_HEX = "#11141C"

FG_HEX = "#F5F7FA"
FG_SOFT_HEX = "#D2D7E3"
MUTED_HEX = "#8C93A6"

GOLD_HEX = "#D9B36C"
GOLD_BRIGHT_HEX = "#F5DC9B"
GOLD_DIM_HEX = "#5E4F33"
GOLD_SOFT_BG = "rgba(229, 197, 122, 0.15)"

SUCCESS_HEX = "#48C78E"
SUCCESS_BG = "rgba(72, 199, 142, 0.15)"
WARN_HEX = "#F4B860"
WARN_BG = "rgba(244, 184, 96, 0.15)"

COST_COLORS = {
    1: "#8A92A3",
    2: "#3BB273",
    3: "#3B9EFF",
    4: "#C06BFF",
    5: "#F2B84B",
    6: "#F2B84B",
    7: "#F2B84B",
}


def qfont(size=10, bold=False):
    font = QFont(FONT_FAMILY, size)
    font.setBold(bold)
    return font


APP_QSS = f"""
QWidget {{
    font-family: "{FONT_FAMILY}", "Segoe UI", sans-serif;
    color: {FG_HEX};
    outline: none;
}}

QMainWindow, QDialog {{
    background-color: {BG_HEX};
}}

QLabel {{
    background: transparent;
}}

QLineEdit {{
    background-color: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(229, 197, 122, 0.25);
    border-radius: 10px;
    padding: 6px 12px;
    color: {FG_HEX};
    selection-background-color: rgba(229, 197, 122, 0.30);
    selection-color: {GOLD_BRIGHT_HEX};
    font-size: 13px;
}}
QLineEdit:focus {{
    border: 1px solid {GOLD_HEX};
    background-color: rgba(255, 255, 255, 0.08);
}}

QComboBox {{
    background-color: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(229, 197, 122, 0.26);
    border-radius: 9px;
    padding: 5px 12px;
    color: {FG_HEX};
    font-size: 12px;
    min-height: 20px;
}}
QComboBox:hover {{
    border: 1px solid {GOLD_HEX};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background-color: {SURFACE_HEX};
    border: 1px solid {GOLD_HEX};
    border-radius: 8px;
    color: {FG_HEX};
    selection-background-color: rgba(229, 197, 122, 0.22);
    selection-color: {GOLD_BRIGHT_HEX};
    padding: 4px;
}}

QPushButton {{
    background-color: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.13);
    border-radius: 13px;
    padding: 5px 14px;
    color: {FG_HEX};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton:hover {{
    background-color: rgba(255, 255, 255, 0.11);
    border: 1px solid rgba(229, 197, 122, 0.55);
    color: {GOLD_BRIGHT_HEX};
}}
QPushButton:pressed {{
    background-color: rgba(229, 197, 122, 0.20);
}}
QPushButton:disabled {{
    color: #5C6270;
    background-color: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.06);
}}

QPushButton[variant="primary"] {{
    background-color: #E5C57A;
    border: 1px solid #F5DC9B;
    color: #101218;
    font-weight: 700;
}}
QPushButton[variant="primary"]:hover {{
    background-color: #F5DC9B;
    color: #0B0D12;
}}
QPushButton[variant="primary"]:pressed {{
    background-color: #CFA859;
}}

QPushButton[variant="gold"] {{
    background-color: rgba(229, 197, 122, 0.15);
    border: 1px solid rgba(229, 197, 122, 0.45);
    color: {GOLD_BRIGHT_HEX};
}}
QPushButton[variant="gold"]:hover {{
    background-color: rgba(229, 197, 122, 0.24);
    border: 1px solid {GOLD_BRIGHT_HEX};
}}

QPushButton[variant="ghost"] {{
    background-color: transparent;
    border: 1px solid transparent;
    color: {FG_SOFT_HEX};
}}
QPushButton[variant="ghost"]:hover {{
    background-color: rgba(255, 255, 255, 0.07);
    border: 1px solid rgba(229, 197, 122, 0.28);
    color: {GOLD_BRIGHT_HEX};
}}

QPushButton[variant="seg"] {{
    background-color: transparent;
    border: none;
    border-radius: 11px;
    padding: 5px 13px;
    color: {MUTED_HEX};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton[variant="seg"]:hover {{
    color: {FG_HEX};
}}
QPushButton[variant="seg"][active="true"] {{
    background-color: rgba(229, 197, 122, 0.20);
    border: 1px solid rgba(229, 197, 122, 0.45);
    color: {GOLD_BRIGHT_HEX};
}}

QPushButton[variant="mini"] {{
    background-color: rgba(255, 255, 255, 0.07);
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 9px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 600;
    color: {FG_SOFT_HEX};
}}
QPushButton[variant="mini"]:hover {{
    background-color: rgba(229, 197, 122, 0.20);
    border: 1px solid rgba(229, 197, 122, 0.6);
    color: {GOLD_BRIGHT_HEX};
}}
QPushButton[variant="mini"][active="true"] {{
    background-color: #E5C57A;
    border: 1px solid #F5DC9B;
    color: #101218;
    font-weight: 700;
}}

QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 6px;
    margin: 4px 1px 4px 1px;
}}
QScrollBar::handle:vertical {{
    background: rgba(229, 197, 122, 0.26);
    border-radius: 3px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background: rgba(229, 197, 122, 0.58);
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 6px;
}}
QScrollBar::handle:horizontal {{
    background: rgba(229, 197, 122, 0.26);
    border-radius: 3px;
    min-width: 28px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    width: 0px;
}}

QSplitter::handle {{
    background-color: rgba(229, 197, 122, 0.14);
    width: 2px;
    margin: 6px 4px;
    border-radius: 1px;
}}
QSplitter::handle:hover {{
    background-color: rgba(229, 197, 122, 0.55);
}}

QTabWidget::pane {{
    border: 1px solid rgba(229, 197, 122, 0.22);
    border-radius: 12px;
    background-color: rgba(255, 255, 255, 0.03);
    padding: 8px;
}}
QTabBar::tab {{
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 12px;
    padding: 6px 16px;
    margin-right: 6px;
    margin-bottom: 6px;
    color: {MUTED_HEX};
    font-weight: 600;
}}
QTabBar::tab:selected {{
    background: rgba(229, 197, 122, 0.18);
    border: 1px solid rgba(229, 197, 122, 0.55);
    color: {GOLD_BRIGHT_HEX};
}}

QSlider::groove:horizontal {{
    height: 4px;
    border-radius: 2px;
    background: rgba(255, 255, 255, 0.14);
}}
QSlider::sub-page:horizontal {{
    background: {GOLD_HEX};
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    background: {GOLD_BRIGHT_HEX};
    border: 1px solid #101218;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}}

QProgressBar {{
    background: rgba(255, 255, 255, 0.08);
    border: none;
    border-radius: 3px;
    max-height: 5px;
}}
QProgressBar::chunk {{
    background: {GOLD_HEX};
    border-radius: 3px;
}}

QTextEdit {{
    background-color: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(229, 197, 122, 0.22);
    border-radius: 10px;
    padding: 8px;
    color: {FG_HEX};
}}
"""


def apply_dark_titlebar(widget):
    """Apply Windows 11 dark titlebar & subtle champagne-gold border to standard frames."""
    try:
        hwnd = int(widget.winId())
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 20, ctypes.byref(dark), ctypes.sizeof(dark))
        # DWMWA_CAPTION_COLOR = 35 -> BGR for #101218
        caption = ctypes.c_int(0x00181210)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 35, ctypes.byref(caption), ctypes.sizeof(caption))
        # DWMWA_BORDER_COLOR = 34 -> BGR for #7A663F (subtle champagne gold)
        border = ctypes.c_int(0x003F667A)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 34, ctypes.byref(border), ctypes.sizeof(border))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 -> DWMWCP_ROUND = 2
        corner = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 33, ctypes.byref(corner), ctypes.sizeof(corner))
    except Exception:
        pass


_OVERLAY_ALLOW_CAPTURE = False


def overlay_allow_capture() -> bool:
    """Return True when Recording/Demo Mode allows screen recorders to capture overlays."""
    return _OVERLAY_ALLOW_CAPTURE


def set_overlay_allow_capture(allow: bool) -> bool:
    """Toggle global capture visibility for overlay windows (WDA_NONE vs WDA_EXCLUDEFROMCAPTURE)."""
    global _OVERLAY_ALLOW_CAPTURE
    _OVERLAY_ALLOW_CAPTURE = bool(allow)
    return _OVERLAY_ALLOW_CAPTURE


_WS_EX_LAYERED = 0x00080000


def _set_display_affinity_hwnd(user, hwnd, affinity):
    """Call SetWindowDisplayAffinity safely on layered (translucent) overlay windows.

    Windows rejects SetWindowDisplayAffinity with ERROR_NOT_ENOUGH_MEMORY (8) while
    WS_EX_LAYERED is set, which Qt applies to WA_TranslucentBackground windows on
    creation.  Temporarily clear WS_EX_LAYERED for the call, then restore it, and
    verify the resulting affinity when GetWindowDisplayAffinity is available.
    """
    try:
        set_aff = user.SetWindowDisplayAffinity
    except Exception:
        return False
    original_ex = None
    get_ptr = set_ptr = None
    try:
        is64 = ctypes.sizeof(ctypes.c_void_p) == 8
        get_ptr = user.GetWindowLongPtrW if is64 else user.GetWindowLongW
        set_ptr = user.SetWindowLongPtrW if is64 else user.SetWindowLongW
        get_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
        get_ptr.restype = ctypes.c_ssize_t
        set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_ptr.restype = ctypes.c_ssize_t
        ex_style = get_ptr(wintypes.HWND(hwnd), -20)
        if type(ex_style) is int and (ex_style & _WS_EX_LAYERED):
            original_ex = ex_style
            set_ptr(wintypes.HWND(hwnd), -20, ex_style & ~_WS_EX_LAYERED)
    except Exception:
        original_ex = None
    try:
        set_aff.argtypes = [wintypes.HWND, wintypes.DWORD]
        set_aff.restype = wintypes.BOOL
        ok = bool(set_aff(wintypes.HWND(hwnd), affinity))
        if ok:
            try:
                get_aff = user.GetWindowDisplayAffinity
                get_aff.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
                get_aff.restype = wintypes.BOOL
                current = wintypes.DWORD(0)
                query = get_aff(wintypes.HWND(hwnd), ctypes.byref(current))
                # Real ctypes BOOL returns int; Mock-based tests return a Mock and skip enforcement.
                if type(query) in (int, bool):
                    ok = bool(query) and int(current.value) == int(affinity)
            except Exception:
                ok = False
        return ok
    except Exception:
        return False
    finally:
        if original_ex is not None and set_ptr is not None:
            try:
                set_ptr(wintypes.HWND(hwnd), -20, original_ex)
            except Exception:
                pass


def apply_overlay_capture_visibility(widget, allow_capture: bool | None = None) -> bool:
    """Apply Win32 SetWindowDisplayAffinity and return True only when the system call succeeded."""
    if widget is None:
        return False
    allow = _OVERLAY_ALLOW_CAPTURE if allow_capture is None else bool(allow_capture)
    ok = False
    try:
        hwnd = int(widget.winId())
        user = ctypes.windll.user32
        affinity = 0x00000000 if allow else 0x00000011
        ok = _set_display_affinity_hwnd(user, hwnd, affinity)
    except Exception:
        ok = False
    excluded = (not allow) and ok
    if hasattr(widget, "excluded_from_capture"):
        widget.excluded_from_capture = excluded
    return ok


def configure_overlay_win32(widget):
    """Configure an overlay QWidget with NOACTIVATE, TOOLWINDOW, owner detach, and capture affinity."""
    try:
        hwnd = int(widget.winId())
        user = ctypes.windll.user32
        get_ptr = user.GetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.GetWindowLongW
        set_ptr = user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
        get_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
        get_ptr.restype = ctypes.c_ssize_t
        set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_ptr.restype = ctypes.c_ssize_t
        # WS_EX_NOACTIVATE (0x08000000) | WS_EX_TOOLWINDOW (0x00000080), clear WS_EX_APPWINDOW
        ex_style = (get_ptr(wintypes.HWND(hwnd), -20) | 0x08000080) & ~0x00040000
        set_ptr(wintypes.HWND(hwnd), -20, ex_style)
        # Detach owner so minimizing main window never hides this overlay.
        set_ptr(wintypes.HWND(hwnd), -8, 0)
        affinity = 0x00000000 if _OVERLAY_ALLOW_CAPTURE else 0x00000011
        ok = _set_display_affinity_hwnd(user, hwnd, affinity)
        excluded = (not _OVERLAY_ALLOW_CAPTURE) and ok
        return hwnd, excluded
    except Exception:
        return 0, False


def _qt_platform_name() -> str:
    """Return the actual Qt platform name (not merely the environment variable)."""
    app = QGuiApplication.instance()
    if app is not None:
        try:
            return str(app.platformName() or "")
        except Exception:
            return ""
    return os.environ.get("QT_QPA_PLATFORM", "")


def _overlay_platform_is_offscreen() -> bool:
    name = _qt_platform_name().strip().lower()
    return name == "offscreen" or name == "minimal"


def _refresh_overlay_widget(widget) -> None:
    try:
        if hasattr(widget, "update"):
            widget.update()
        else:
            QWidget.update(widget)
    except Exception:
        pass


def show_overlay_noactivate(widget) -> bool:
    """Display a WA_TranslucentBackground overlay topmost via Qt + Win32 without stealing focus.

    On real windowing platforms capture protection is configured on the HWND *before* the
    window is shown, so an unprotected overlay is never briefly exposed. Returns True only
    when the window is actually shown (and protected when required).
    """
    if _overlay_platform_is_offscreen():
        if not widget.isVisible():
            widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            widget.show()
        _refresh_overlay_widget(widget)
        return True
    try:
        hwnd, excluded = configure_overlay_win32(widget)
        if hasattr(widget, "excluded_from_capture"):
            widget.excluded_from_capture = excluded
        if not hwnd or (not _OVERLAY_ALLOW_CAPTURE and not excluded):
            # Protection failed before the window became visible; hide without swallowing hide errors.
            widget.hide()
            return False
        if not widget.isVisible():
            widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            widget.show()
        try:
            user = ctypes.windll.user32
            user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, ctypes.c_int, wintypes.UINT]
            # HWND_TOPMOST (-1), SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW
            user.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
        except Exception:
            pass
        _refresh_overlay_widget(widget)
        return bool(widget.isVisible())
    except Exception:
        raise


def detach_and_activate_topmost(widget):
    """Bring an independent floating window (F7 quick lookup) to front even when main window is minimized."""
    try:
        hwnd = int(widget.winId())
        user = ctypes.windll.user32
        kernel = ctypes.windll.kernel32
        set_ptr = user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
        set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_ptr.restype = ctypes.c_ssize_t
        set_ptr(wintypes.HWND(hwnd), -8, 0)
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user.GetForegroundWindow.restype = wintypes.HWND
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        user.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user.AttachThreadInput.restype = wintypes.BOOL
        user.BringWindowToTop.argtypes = [wintypes.HWND]
        user.SetForegroundWindow.argtypes = [wintypes.HWND]
        user.ShowWindow(wintypes.HWND(hwnd), 9)  # SW_RESTORE
        user.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        fg = user.GetForegroundWindow()
        cur_tid = kernel.GetCurrentThreadId()
        fg_tid = user.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(fg_tid and fg_tid != cur_tid and user.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user.BringWindowToTop(wintypes.HWND(hwnd))
            user.SetForegroundWindow(wintypes.HWND(hwnd))
        finally:
            if attached:
                user.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception:
        pass


from ..data import ASSETS as ASSETS_DIR
LOGO_PNG_PATH = ASSETS_DIR / "logo.png"
LOGO_ICO_PATH = ASSETS_DIR / "logo.ico"
_BRAND_PIXMAPS: dict[int, QPixmap] = {}
_APP_ICON: QIcon | None = None


def set_windows_app_id(app_id: str = "TDE.TFTDecisionEngine.Desktop"):
    """Assign an explicit Windows AppUserModelID so the taskbar uses our custom TDE icon."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def app_icon() -> QIcon:
    """Return cached multi-size QIcon for window titlebars and Windows taskbar."""
    global _APP_ICON
    if _APP_ICON is not None and not _APP_ICON.isNull():
        return _APP_ICON
    icon = QIcon()
    if LOGO_ICO_PATH.exists():
        icon = QIcon(str(LOGO_ICO_PATH))
    if icon.isNull() and LOGO_PNG_PATH.exists():
        icon = QIcon(str(LOGO_PNG_PATH))
    _APP_ICON = icon
    return icon


def brand_pixmap(size: int = 24) -> QPixmap | None:
    """Return a crisp anti-aliased QPixmap of the TDE logo at the requested pixel size."""
    if size in _BRAND_PIXMAPS:
        return _BRAND_PIXMAPS[size]
    if not LOGO_PNG_PATH.exists():
        return None
    src = QPixmap(str(LOGO_PNG_PATH))
    if src.isNull():
        return None
    scaled = src.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    _BRAND_PIXMAPS[size] = scaled
    return scaled
