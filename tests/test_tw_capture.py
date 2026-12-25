from unittest.mock import Mock, patch

import pytest

from tft_assistant import capture
from tft_assistant.qt_ui.app import QtApp


@pytest.mark.parametrize('trigger', ['auto', 'hotkey', 'overlay'])
def test_no_hide_for_standalone_scan(trigger):
    win = Mock(closed=False, session=None, board_scan_busy=False, recording_mode=False, capture_inflight=False)
    win.overlay.excluded_from_capture = False
    target = capture.Window(10, 'TFT', 2560, 1440, True)
    catalog = object()
    with patch.object(capture, 'is_foreground', return_value=True):
        QtApp._capture_board_visible(win, target, catalog, trigger)
    win.overlay.hide_overlay.assert_not_called()
    win._start_board_scan.assert_called_once_with(None, catalog, restore=False, trigger=trigger, target=target)
    assert not win.capture_inflight


def test_fullscreen_shop_uses_physical_size_and_ignores_overlay(monkeypatch):
    target = capture.Window(10, 'TFT', 2560, 1440, True)
    stream = capture.GameFrames()
    def rect(handle, ptr):
        ptr._obj.right, ptr._obj.bottom = 3840, 2160
        return True
    user = Mock(GetClientRect=rect)
    monkeypatch.setattr(capture.ctypes, 'windll', Mock(user32=user), raising=False)
    with patch.object(capture, 'is_foreground', side_effect=[True, True, True, False]), \
            patch.object(stream, 'grab', return_value='strip') as grab:
        box = (.18, .875, .82, .998)
        assert stream.foreground_strip(target, box) == ('strip', (3840, 2160))
        grab.assert_called_once_with(target, 2458, 266, offset=(691, 1890))
        assert stream.foreground_strip(target, box) == (None, None)


def test_drop_frame_when_losing_focus():
    stream = capture.GameFrames()
    target = capture.Window(10, 'TFT', 2560, 1440, True)
    with patch.object(capture, 'is_foreground', side_effect=[True, False]), \
            patch.object(stream, 'grab', return_value=Mock(size=(2560, 1440))), \
            patch.object(stream, 'close') as close:
        with pytest.raises(ValueError, match='切出'):
            stream.foreground_frame(target)
        close.assert_called_once()


def test_apply_overlay_capture_visibility_checks_system_call_result(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    user = _LayeredWindowWin32(exstyle=0x00000000, set_ok=False)
    monkeypatch.setattr(theme, "_USER32", user)
    widget = SimpleNamespace(winId=lambda: 123, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    user.set_ok_flag = True
    widget.excluded_from_capture = False
    assert theme.apply_overlay_capture_visibility(widget, False) is True
    assert widget.excluded_from_capture is True
    assert user.affinity == 0x11


class _FakeWin32Fn:
    def __init__(self, fn):
        self._fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._fn(*args)


class _LayeredWindowWin32:
    """Emulates Windows API contracts: BOOL/int returns, LastError, layered affinity rejection."""

    def __init__(self, *, exstyle=0x00080088, set_ok=True, query_value=None,
                 restore_fail=False, restore_no_op=False, get_fail=False,
                 restore_read_fail=False, ignore_affinity_writes=False, on_affinity=None):
        import ctypes

        self._ctypes = ctypes
        self.exstyle = exstyle  # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED
        self.owner = 0
        self.affinity = 0
        self.set_ok_flag = set_ok
        self.query_value = query_value
        self.restore_fail = restore_fail
        self.restore_no_op = restore_no_op
        self.get_fail = get_fail
        self.restore_read_fail = restore_read_fail
        self.ignore_affinity_writes = ignore_affinity_writes
        self.on_affinity = on_affinity
        self._cleared_layered = False
        self.calls = []
        self.SetWindowDisplayAffinity = _FakeWin32Fn(self._set_affinity)
        self.GetWindowDisplayAffinity = _FakeWin32Fn(self._get_affinity)
        self.GetWindowLongPtrW = _FakeWin32Fn(self._get_long)
        self.SetWindowLongPtrW = _FakeWin32Fn(self._set_long)

    def _get_long(self, hwnd, index):
        if self.get_fail or (self.restore_read_fail and self._cleared_layered):
            self._ctypes.set_last_error(5)
            return 0
        if index == -20:
            return self.exstyle
        if index == -8:
            return self.owner
        return 0

    def _set_long(self, hwnd, index, value):
        self.calls.append(("set_long", index, value))
        value = int(value)
        if index == -20:
            previous = self.exstyle
            restoring_layered = bool(value & 0x80000) and self._cleared_layered
            if restoring_layered and self.restore_fail:
                self._ctypes.set_last_error(5)
                return 0
            if restoring_layered and self.restore_no_op:
                return previous
            if not (value & 0x80000):
                self._cleared_layered = True
            elif restoring_layered:
                self._cleared_layered = False
            self.exstyle = value & 0xFFFFFFFF
            return previous
        if index == -8:
            previous = self.owner
            self.owner = value
            return previous
        return 0

    def _set_affinity(self, hwnd, affinity):
        self.calls.append(("set_affinity", int(affinity), self.exstyle & 0x80000))
        if self.on_affinity is not None:
            self.on_affinity(self)
        if not self.set_ok_flag:
            self._ctypes.set_last_error(8)
            return 0
        if self.exstyle & 0x80000:
            # Real Windows returns False with ERROR_NOT_ENOUGH_MEMORY (8) for layered windows.
            self._ctypes.set_last_error(8)
            return 0
        if not self.ignore_affinity_writes:
            self.affinity = int(affinity)
        return 1

    def _get_affinity(self, hwnd, ptr):
        self.calls.append(("get_affinity",))
        ptr._obj.value = self.affinity if self.query_value is None else int(self.query_value)
        return 1


def test_layered_overlay_clears_ws_ex_layered_for_affinity_and_restores_it(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    user = _LayeredWindowWin32()
    monkeypatch.setattr(theme, "_USER32", user)
    widget = SimpleNamespace(winId=lambda: 777, excluded_from_capture=False)
    assert theme.apply_overlay_capture_visibility(widget, False) is True
    assert widget.excluded_from_capture is True
    # Layered flag was cleared only for the affinity call and restored afterwards.
    assert user.affinity == 0x11
    assert user.exstyle & 0x80000
    seq = [c[0] for c in user.calls]
    assert seq.index("set_long") < seq.index("set_affinity") < len(seq) - 1
    assert ("set_long", -20, 0x00080088) in user.calls
    assert ("set_affinity", 0x11, 0) in user.calls
    # Affinity readback happens after restoring WS_EX_LAYERED.
    last_set_long = max(i for i, c in enumerate(user.calls) if c[0] == "set_long")
    last_get_aff = max(i for i, c in enumerate(user.calls) if c[0] == "get_affinity")
    assert last_set_long < last_get_aff

    # Recording mode on (WDA_NONE) and back off (exclude) both succeed on layered windows.
    assert theme.apply_overlay_capture_visibility(widget, True) is True
    assert widget.excluded_from_capture is False
    assert user.affinity == 0
    assert theme.apply_overlay_capture_visibility(widget, False) is True
    assert widget.excluded_from_capture is True
    assert user.affinity == 0x11
    assert user.exstyle & 0x80000


def test_layered_overlay_affinity_failure_or_query_mismatch_fails_closed(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    # SetWindowDisplayAffinity returns False -> fail closed and restore WS_EX_LAYERED.
    user = _LayeredWindowWin32(set_ok=False)
    monkeypatch.setattr(theme, "_USER32", user)
    widget = SimpleNamespace(winId=lambda: 778, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert user.exstyle & 0x80000

    # Set succeeds but GetWindowDisplayAffinity query does not match -> fail closed.
    mismatch = _LayeredWindowWin32(query_value=0)
    monkeypatch.setattr(theme, "_USER32", mismatch)
    widget.excluded_from_capture = True
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert mismatch.exstyle & 0x80000

    # Write silently ignored: Set returns success but readback stays old affinity -> fail closed.
    ignored = _LayeredWindowWin32(ignore_affinity_writes=True)
    monkeypatch.setattr(theme, "_USER32", ignored)
    widget.excluded_from_capture = True
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert ignored.exstyle & 0x80000

    # configure_overlay_win32 also fails closed and keeps the layered style intact.
    fail_user = _LayeredWindowWin32(set_ok=False)
    monkeypatch.setattr(theme, "_USER32", fail_user)
    frame = SimpleNamespace(winId=lambda: 779)
    hwnd, excluded = theme.configure_overlay_win32(frame)
    assert hwnd == 779 and excluded is False
    assert fail_user.exstyle & 0x80000


def test_configure_overlay_win32_succeeds_on_layered_window(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    user = _LayeredWindowWin32()
    monkeypatch.setattr(theme, "_USER32", user)
    frame = SimpleNamespace(winId=lambda: 780)
    hwnd, excluded = theme.configure_overlay_win32(frame)
    assert hwnd == 780 and excluded is True
    assert user.affinity == 0x11
    assert user.exstyle & 0x80000
    assert user.owner == 0
    assert user.exstyle & 0x08000080 == 0x08000080


def test_real_windll_last_error_binding_distinguishes_zero_value_and_error(monkeypatch):
    import ctypes
    from ctypes import wintypes
    from tft_assistant.qt_ui import theme

    monkeypatch.setattr(theme, "_USER32", None)
    real_user = theme._user32()
    assert isinstance(real_user, ctypes.WinDLL)
    real_user.GetDesktopWindow.restype = wintypes.HWND
    get = real_user.GetWindowLongPtrW
    get.argtypes = [wintypes.HWND, ctypes.c_int]
    get.restype = ctypes.c_ssize_t

    invalid = wintypes.HWND(0x7FFFFFFF)
    ctypes.set_last_error(0)
    value = get(invalid, -20)
    error = ctypes.get_last_error()
    assert value == 0 and error != 0
    assert theme._get_extended_style(real_user, invalid) is None

    desktop = wintypes.HWND(real_user.GetDesktopWindow())
    assert desktop.value
    ctypes.set_last_error(0)
    value = get(desktop, -20)
    error = ctypes.get_last_error()
    assert value == 0 and error == 0
    assert theme._get_extended_style(real_user, desktop) == 0
    # A legitimate zero-valued window long with last-error 0 is a valid read, not failure.
    ctypes.set_last_error(0)
    value = get(desktop, -21)
    error = ctypes.get_last_error()
    assert value == 0 and error == 0
    assert theme._get_extended_style(real_user, desktop, index=-21) == 0


def test_layered_restore_pre_read_failure_fails_closed_without_style_overwrite(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    user = _LayeredWindowWin32(exstyle=0x08080088, restore_read_fail=True)
    monkeypatch.setattr(theme, "_USER32", user)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    widget = SimpleNamespace(winId=lambda: 786, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    # Restore-before-read failed: no restore write may be attempted with a fabricated 0 style.
    after_aff_index = next(i for i, c in enumerate(user.calls) if c[0] == "set_affinity")
    restore_writes = [c for c in user.calls[after_aff_index + 1:] if c[0] == "set_long"]
    assert restore_writes == []
    # Other style bits (NOACTIVATE / TOOLWINDOW) were never overwritten by a zero template.
    assert user.exstyle & 0x08000000
    assert user.exstyle & 0x00000080
    assert not any(c[0] == "set_long" and c[2] == 0 for c in user.calls)


def test_restore_pre_read_failure_hides_and_warns_via_real_app_path(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module, theme

    statuses, records = [], []
    flags = {"overlay": True, "detail": True, "shop": True}

    class _Widget:
        def __init__(self, name):
            self.name = name
            self.excluded_from_capture = True

        def winId(self):
            return 950 + len(self.name)

        def isVisible(self):
            return flags[self.name]

        def hide_overlay(self):
            flags[self.name] = False

        def hide_popup(self):
            flags[self.name] = False

        def hide(self):
            flags[self.name] = False

    overlay, detail, shop = _Widget("overlay"), _Widget("detail"), _Widget("shop")
    overlay.detail_popup = detail
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
        _capture_failures=lambda: app_module.QtApp._capture_failures(dummy),
    )
    _bind_capture_methods(dummy, app_module)
    user = _LayeredWindowWin32(exstyle=0x08080088, restore_read_fail=True)
    monkeypatch.setattr(theme, "_USER32", user)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: records.append((a, kw)))

    app_module.QtApp.set_recording_mode(dummy, False)
    assert flags == {"overlay": False, "detail": False, "shop": False}
    assert all(w.excluded_from_capture is False for w in (overlay, detail, shop))
    assert set(dummy._capture_protection_failures) == {"悬浮窗", "详情弹窗", "商店高亮框"}
    assert all(entry["hidden"] for entry in dummy._capture_protection_failures.values())
    warning = dummy._capture_protection_warning
    for label in ("悬浮窗", "详情弹窗", "商店高亮框"):
        assert label in warning
    assert "警告" in statuses[-1] and "已恢复" not in statuses[-1]
    assert user.exstyle & 0x08000000 and user.exstyle & 0x00000080
    assert not any(c[0] == "set_long" and c[2] == 0 for c in user.calls)
    failure = next(kw for a, kw in records if a and a[0] == "overlay.capture_protection_restore_failed")
    assert failure["failed"] == ["悬浮窗", "详情弹窗", "商店高亮框"]


def test_layered_restore_failure_or_missing_readback_fails_closed(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    # Restore write returns 0 with LastError != 0 -> overall failure.
    restore_fail = _LayeredWindowWin32(restore_fail=True)
    monkeypatch.setattr(theme, "_USER32", restore_fail)
    widget = SimpleNamespace(winId=lambda: 781, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert not (restore_fail.exstyle & 0x80000)

    # Restore write reports success but final extstyle readback misses WS_EX_LAYERED.
    restore_noop = _LayeredWindowWin32(restore_no_op=True)
    monkeypatch.setattr(theme, "_USER32", restore_noop)
    widget.excluded_from_capture = True
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert not (restore_noop.exstyle & 0x80000)

    # GetWindowLongPtrW failure fails closed before any affinity call.
    get_fail = _LayeredWindowWin32(get_fail=True)
    monkeypatch.setattr(theme, "_USER32", get_fail)
    widget.excluded_from_capture = True
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert not any(c[0] == "set_affinity" for c in get_fail.calls)

    # configure_overlay_win32 fails closed on restore failure too.
    cfg_restore_fail = _LayeredWindowWin32(restore_fail=True)
    monkeypatch.setattr(theme, "_USER32", cfg_restore_fail)
    frame = SimpleNamespace(winId=lambda: 782)
    hwnd, excluded = theme.configure_overlay_win32(frame)
    assert hwnd == 782 and excluded is False
    assert not (cfg_restore_fail.exstyle & 0x80000)


def test_layered_concurrent_style_changes_are_preserved_by_bitwise_restore(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    def mutate_style(user):
        # Another component adds WS_EX_TOPMOST and clears WS_EX_TOOLWINDOW mid-call.
        user.exstyle = (user.exstyle | 0x00000008) & ~0x00000080

    user = _LayeredWindowWin32(exstyle=0x00080088, on_affinity=mutate_style)
    monkeypatch.setattr(theme, "_USER32", user)
    widget = SimpleNamespace(winId=lambda: 783, excluded_from_capture=False)
    assert theme.apply_overlay_capture_visibility(widget, False) is True
    assert widget.excluded_from_capture is True
    # LAYERED restored bitwise on the current style: new bit kept, removed bit not resurrected.
    assert user.exstyle & 0x00080000
    assert user.exstyle & 0x00000008
    assert not (user.exstyle & 0x00000080)
    assert user.exstyle == 0x00080008
    # The restore write never used the stale full original style value.
    restore_writes = [c for c in user.calls
                      if c[0] == "set_long" and c[1] == -20 and (c[2] & 0x80000)]
    assert restore_writes and all(c[2] == 0x00080008 for c in restore_writes)


def test_layered_affinity_readback_mismatch_after_restore_fails_closed(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    # Readback happens after layered restore, but reports stale affinity -> fail closed.
    user = _LayeredWindowWin32(query_value=0)
    monkeypatch.setattr(theme, "_USER32", user)
    widget = SimpleNamespace(winId=lambda: 784, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    assert user.exstyle & 0x00080000
    last_set_long = max(i for i, c in enumerate(user.calls) if c[0] == "set_long")
    last_get_aff = max(i for i, c in enumerate(user.calls) if c[0] == "get_affinity")
    assert last_set_long < last_get_aff

    # Recording-mode allow (WDA_NONE) with mismatched readback 17 also fails closed.
    user2 = _LayeredWindowWin32(query_value=0x11)
    monkeypatch.setattr(theme, "_USER32", user2)
    widget.excluded_from_capture = True
    assert theme.apply_overlay_capture_visibility(widget, True) is False
    assert widget.excluded_from_capture is False
    assert user2.exstyle & 0x00080000


def test_recording_mode_restore_theme_failure_hides_shown_window_and_warns(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module, theme

    statuses, records = [], []
    flags = {"overlay": True, "detail": True, "shop": True}

    class _Widget:
        def __init__(self, name):
            self.name = name
            self.excluded_from_capture = True

        def winId(self):
            return 900 + len(self.name)

        def isVisible(self):
            return flags[self.name]

        def hide_overlay(self):
            flags[self.name] = False

        def hide_popup(self):
            flags[self.name] = False

        def hide(self):
            flags[self.name] = False

    overlay = _Widget("overlay")
    detail = _Widget("detail")
    shop = _Widget("shop")
    overlay.detail_popup = detail
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
        _capture_failures=lambda: app_module.QtApp._capture_failures(dummy),
    )
    _bind_capture_methods(dummy, app_module)
    user = _LayeredWindowWin32(query_value=0)  # real theme path fails readback after restore
    monkeypatch.setattr(theme, "_USER32", user)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: records.append((a, kw)))
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)

    app_module.QtApp.set_recording_mode(dummy, False)
    assert dummy.recording_mode is False
    assert flags == {"overlay": False, "detail": False, "shop": False}
    assert all(w.excluded_from_capture is False for w in (overlay, detail, shop))
    # Real warning aggregation preserved: all three windows reported hidden + warning shown.
    warning = dummy._capture_protection_warning
    for label in ("悬浮窗", "详情弹窗", "商店高亮框"):
        assert label in warning
    assert "已隐藏" in statuses[-1]
    assert "已恢复" not in statuses[-1]
    assert set(dummy._capture_protection_failures) == {"悬浮窗", "详情弹窗", "商店高亮框"}
    assert all(entry["hidden"] for entry in dummy._capture_protection_failures.values())
    failure = next(kw for a, kw in records if a and a[0] == "overlay.capture_protection_restore_failed")
    assert failure["failed"] == ["悬浮窗", "详情弹窗", "商店高亮框"]
    assert user.exstyle & 0x00080000


def _bind_capture_methods(dummy, app_module):
    for name in (
        "_capture_failures", "_widget_visible", "_hide_unprotected_overlay",
        "_set_capture_protection_warning", "_record_capture_failure",
        "_capture_failure_unresolved", "_capture_failure_hidden",
        "_summarize_capture_protection_failures", "_refresh_capture_protection_summary",
        "_refresh_capture_protection_after_overlay_update",
    ):
        method = getattr(app_module.QtApp, name)
        setattr(dummy, name, lambda *args, _m=method, **kwargs: _m(dummy, *args, **kwargs))
    return dummy


def test_recording_mode_restore_failure_warns_and_hides_unprotected_window(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    statuses, records = [], []
    overlay, detail, shop = Mock(), Mock(), Mock()
    overlay.detail_popup = detail
    detail.isVisible.return_value = False
    shop.isVisible.return_value = False
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
        _capture_failures=lambda: app_module.QtApp._capture_failures(dummy),
    )
    _bind_capture_methods(dummy, app_module)
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: records.append((a, kw)))
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility",
                        lambda widget, allow: widget is not detail)

    app_module.QtApp.set_recording_mode(dummy, False)
    assert dummy.recording_mode is False
    assert statuses and "已恢复" not in statuses[-1]
    assert "警告" in statuses[-1] and "详情弹窗" in statuses[-1]
    detail.hide_popup.assert_called_once()
    overlay.hide_overlay.assert_not_called()
    shop.hide.assert_not_called()
    assert any("overlay.capture_protection_restore_failed" in str(a) for a, _ in records)


def test_recording_mode_restore_success_reports_restored_without_hiding(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    statuses = []
    overlay, detail, shop = Mock(), Mock(), Mock()
    overlay.detail_popup = detail
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
        _capture_failures=lambda: app_module.QtApp._capture_failures(dummy),
    )
    _bind_capture_methods(dummy, app_module)
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: None)
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility", lambda widget, allow: True)

    app_module.QtApp.set_recording_mode(dummy, False)
    assert statuses and "已恢复" in statuses[-1] and "警告" not in statuses[-1]
    detail.hide_popup.assert_not_called()
    overlay.hide_overlay.assert_not_called()
    shop.hide.assert_not_called()


class _FakeWidget:
    def __init__(self, visible=False, hide_error=None):
        self.visible = visible
        self.excluded_from_capture = True
        self.calls = []
        self.hide_error = hide_error

    def isVisible(self):
        return self.visible

    def setAttribute(self, *args):
        self.calls.append(("setAttribute",))

    def show(self):
        self.visible = True
        self.calls.append(("show",))

    def hide(self):
        self.calls.append(("hide",))
        if self.hide_error:
            raise self.hide_error
        self.visible = False

    def update(self):
        self.calls.append(("update",))


def test_show_overlay_noactivate_hides_before_show_when_capture_protection_fails(monkeypatch):
    from tft_assistant.qt_ui import theme

    widget = _FakeWidget(visible=False)
    monkeypatch.setattr(theme, "_overlay_platform_is_offscreen", lambda: False)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(theme, "configure_overlay_win32", lambda target: (123, False))
    assert theme.show_overlay_noactivate(widget) is False
    assert ("hide",) in widget.calls
    assert ("show",) not in widget.calls
    assert widget.isVisible() is False
    assert widget.excluded_from_capture is False


def test_show_overlay_noactivate_clicks_protection_before_showing(monkeypatch):
    from tft_assistant.qt_ui import theme

    order = []
    widget = _FakeWidget(visible=False)

    def configure(target):
        order.append("protect")
        return 123, True

    def show():
        order.append("show")
        widget.visible = True

    widget.show = show
    monkeypatch.setattr(theme, "_overlay_platform_is_offscreen", lambda: False)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(theme, "configure_overlay_win32", configure)
    assert theme.show_overlay_noactivate(widget) is True
    assert order == ["protect", "show"]
    assert widget.visible is True
    assert widget.excluded_from_capture is True


def test_show_overlay_noactivate_propagates_hide_failure(monkeypatch):
    from tft_assistant.qt_ui import theme

    widget = _FakeWidget(visible=False, hide_error=RuntimeError("hide failed"))
    monkeypatch.setattr(theme, "_overlay_platform_is_offscreen", lambda: False)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(theme, "configure_overlay_win32", lambda target: (123, False))
    with pytest.raises(RuntimeError, match="hide failed"):
        theme.show_overlay_noactivate(widget)
    assert ("show",) not in widget.calls


def test_overlay_platform_detection_uses_qt_platform_not_env(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from tft_assistant.qt_ui import theme

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows" if app.platformName().lower() == "offscreen" else "offscreen")
    assert theme._qt_platform_name() == (app.platformName() or "")

    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    monkeypatch.setattr(theme, "_qt_platform_name", lambda: "offscreen")
    assert theme._overlay_platform_is_offscreen() is True

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(theme, "_qt_platform_name", lambda: "windows")
    assert theme._overlay_platform_is_offscreen() is False
    widget = _FakeWidget(visible=False)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(theme, "configure_overlay_win32", lambda target: (123, False))
    assert theme.show_overlay_noactivate(widget) is False
    assert ("show",) not in widget.calls and ("hide",) in widget.calls


def test_recording_mode_hide_failure_is_reported_not_swallowed(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    statuses, records = [], []
    overlay, detail, shop = Mock(), Mock(), Mock()
    overlay.detail_popup = detail
    detail.hide_popup.side_effect = RuntimeError("hide failed")
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
        _capture_failures=lambda: app_module.QtApp._capture_failures(dummy),
    )
    _bind_capture_methods(dummy, app_module)
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: records.append((a, kw)))
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility",
                        lambda widget, allow: widget is not detail)
    shop.isVisible.return_value = False
    app_module.QtApp.set_recording_mode(dummy, False)
    assert statuses and "警告" in statuses[-1]
    assert "隐藏未受保护窗口失败" in statuses[-1] and "RuntimeError" in statuses[-1]
    assert "已隐藏" not in statuses[-1]
    events = [a[0] for a, _ in records]
    assert "overlay.protection_hide_failed" in events
    failure = next(kw for a, kw in records if a[0] == "overlay.capture_protection_restore_failed")
    assert failure["failed"] == ["详情弹窗"]
    assert failure["hide_failed"] and "详情弹窗" in failure["hide_failed"][0]


class _DetailStub:
    def __init__(self, visible=False, hide_error=None, stick_visible=False):
        self.visible = visible
        self.excluded_from_capture = False
        self.hide_error = hide_error
        self.stick_visible = stick_visible
        self.hide_calls = 0

    def isVisible(self):
        return self.visible

    def hide_popup(self):
        self.hide_calls += 1
        if self.hide_error:
            raise self.hide_error
        if not self.stick_visible:
            self.visible = False


class _OverlayStub:
    def __init__(self, detail=None, events=None):
        self.visible = False
        self.excluded_from_capture = False
        self.fail_show = False
        self.detail_popup = detail
        self.user_calls = []
        self.events = events if events is not None else []

    def isVisible(self):
        return self.visible

    def update_structured(self, payload, show, catalog=None):
        self.user_calls.append(("update_structured", show))
        self.events.append(("overlay.update_structured", show))
        if show and self.fail_show:
            self.visible = False
            self.excluded_from_capture = False
            return
        self.visible = bool(show)
        self.excluded_from_capture = bool(show)

    def update(self, hint, show):
        self.user_calls.append(("update", show))
        self.events.append(("overlay.update", show))
        self.visible = bool(show)

    def hide_overlay(self):
        self.user_calls.append(("hide_overlay",))
        self.events.append(("overlay.hide_overlay",))
        self.visible = False
        self.excluded_from_capture = False

    def hide(self):
        self.user_calls.append(("hide",))
        self.visible = False


def _app_stub(app_module, overlay, statuses, events=None):
    from types import SimpleNamespace

    events = events if events is not None else []

    def status(msg):
        statuses.append(msg)
        events.append(("status", msg))

    dummy = SimpleNamespace(
        overlay=overlay, closed=False,
        window_picker=SimpleNamespace(currentIndex=lambda: 0),
        windows=[], session=None, overlay_manual_show=True,
        capture_inflight=False, recording_mode=False, overlay_enabled=True,
        shop_highlight=None, overlay_prefs={}, auto_board_scan=False,
        shop_highlight_enabled=False, shop_sound_enabled=False, jev=None,
        ranking_catalog=None, catalog=None,
        _last_shop_fingerprint=None,
        hotkey_config={"capture": "F8", "quick_lookup": "F7"},
        _capture_protection_warning="", _capture_protection_failures={},
        _persist_overlay_flags=lambda: None,
        set_status=status,
        auto_board_scan_changed=lambda enabled: None,
        _build_board_overlay_payload=lambda: None,
    )
    _bind_capture_methods(dummy, app_module)
    dummy.set_recording_mode = lambda enabled: app_module.QtApp.set_recording_mode(dummy, enabled)
    dummy.update_overlay = lambda: app_module.QtApp.update_overlay(dummy)
    return dummy


def test_reset_overlay_prefs_does_not_overwrite_capture_failure_warning(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    statuses, events = [], []
    detail = _DetailStub(visible=False)
    overlay = _OverlayStub(detail, events=events)
    dummy = _app_stub(app_module, overlay, statuses, events=events)
    dummy.overlay_enabled = False
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: None)
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility",
                        lambda widget, allow: widget is not detail)

    app_module.QtApp.reset_overlay_prefs(dummy)
    # Real update_overlay refresh ran rather than being mocked away.
    assert ("overlay.update", False) in events
    assert statuses[-1] == dummy._capture_protection_warning
    assert "警告" in statuses[-1] and "详情弹窗" in statuses[-1]
    assert "已恢复全部商店高亮与提醒开关为默认设置" not in statuses
    # The final warning status is emitted after the real overlay refresh.
    assert events.index(("overlay.update", False)) < len(events) - 1
    assert events[-1] == ("status", dummy._capture_protection_warning)


def test_main_restored_but_child_failed_keeps_warning_through_update_overlay(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    statuses, events = [], []
    detail = _DetailStub(visible=False)
    overlay = _OverlayStub(detail, events=events)
    dummy = _app_stub(app_module, overlay, statuses, events=events)
    dummy._build_board_overlay_payload = lambda: {"items": []}
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: None)
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility",
                        lambda widget, allow: widget is not detail)

    dummy.set_recording_mode(False)
    warning = dummy._capture_protection_warning
    assert "详情弹窗" in warning and "已隐藏" in statuses[-1]
    assert "详情弹窗" in dummy._capture_protection_failures

    # Real update_overlay: main window shows successfully and is protected, child failure remains.
    dummy.update_overlay()
    assert overlay.visible is True and overlay.excluded_from_capture is True
    assert ("overlay.update_structured", True) in events
    assert dummy._capture_protection_warning == warning
    assert "详情弹窗" in dummy._capture_protection_failures

    # Only when every recorded window is protected again may the warning clear.
    detail.excluded_from_capture = True
    dummy.update_overlay()
    assert dummy._capture_protection_failures == {}
    assert dummy._capture_protection_warning == ""


def test_emergency_warning_survives_main_reshow_and_only_clears_when_child_recovers(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    statuses, events = [], []
    detail = _DetailStub(visible=True, stick_visible=True)
    overlay = _OverlayStub(detail, events=events)
    dummy = _app_stub(app_module, overlay, statuses, events=events)
    dummy._build_board_overlay_payload = lambda: {"items": []}
    dummy.recording_mode = True
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: None)
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility", lambda widget, allow: False)

    def assert_emergency(stage):
        warning = dummy._capture_protection_warning
        assert "警告" in warning, stage
        assert "隐藏未受保护窗口失败" in warning, stage
        assert "详情弹窗" in warning and "窗口隐藏后仍可见" in warning, stage
        assert "已隐藏未受保护的悬浮窗" not in warning, stage
        assert statuses[-1] == warning, (stage, statuses[-1])
        assert set(dummy._capture_protection_failures) == {"悬浮窗", "详情弹窗"}, stage

    # Step 1: both windows fail protection; main is hidden successfully, child remains visible.
    dummy.set_recording_mode(False)
    assert overlay.visible is False
    assert detail.visible is True
    assert dummy._capture_protection_failures["悬浮窗"]["hidden"] is True
    assert dummy._capture_protection_failures["详情弹窗"]["hidden"] is False
    assert_emergency("two-window failure")

    # Step 2: main re-show fails again -> must NOT overwrite the urgent child-visible warning.
    overlay.fail_show = True
    dummy.update_overlay()
    assert overlay.visible is False
    assert_emergency("main reshow failure")

    # Step 3: only main recovers (protected and visible) -> emergency warning still preserved.
    overlay.fail_show = False
    dummy.update_overlay()
    assert overlay.visible is True and overlay.excluded_from_capture is True
    warning = dummy._capture_protection_warning
    assert "隐藏未受保护窗口失败" in warning and "详情弹窗" in warning
    assert "悬浮窗" not in warning
    assert statuses[-1] == warning
    assert set(dummy._capture_protection_failures) == {"详情弹窗"}

    # Step 4: child finally recovers protection -> warning clears only now.
    detail.excluded_from_capture = True
    dummy.update_overlay()
    assert dummy._capture_protection_failures == {}
    assert dummy._capture_protection_warning == ""
    assert "隐藏未受保护窗口失败" not in statuses[-1]


def test_recording_mode_hide_without_exception_but_still_visible_is_failure(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    statuses, events = [], []
    detail = _DetailStub(visible=True, stick_visible=True)
    overlay = _OverlayStub(detail, events=events)
    dummy = _app_stub(app_module, overlay, statuses, events=events)
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: events.append(("debug", a)))
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility",
                        lambda widget, allow: widget is not detail)

    dummy.set_recording_mode(False)
    assert detail.hide_calls == 1
    assert detail.visible is True
    assert "隐藏未受保护窗口失败" in statuses[-1]
    assert "已隐藏未受保护的悬浮窗" not in statuses[-1]
    assert "详情弹窗" in dummy._capture_protection_failures
    assert any(e == "debug" and "overlay.protection_hide_failed" in str(a)
               for e, a in events if isinstance(e, str))


def test_reset_overlay_to_initial_keeps_capture_failure_warning(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    statuses = []
    dummy = SimpleNamespace(
        overlay=None, overlay_enabled=False,
        new_state=lambda: statuses.append("new state"),
        update_overlay=lambda: None,
        set_status=statuses.append,
        _capture_protection_warning="警告：防截屏保护恢复失败（悬浮窗）",
    )
    app_module.QtApp.reset_overlay_to_initial(dummy)
    assert statuses[-1] == dummy._capture_protection_warning
    assert "警告" in statuses[-1]


def test_overlay_set_visible_tracks_real_visibility_and_retries_after_failure(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import overlay as overlay_module

    records = []
    state = {"visible": False}
    results = [False, True]

    def fake_show(widget):
        visible = results.pop(0)
        state["visible"] = visible
        return visible

    def fake_hide():
        state["visible"] = False

    dummy = SimpleNamespace(
        visible=False, detail_pinned=False, detail_popup=Mock(),
        isVisible=lambda: state["visible"], hide=fake_hide, _hide_popup_now=lambda: None,
    )
    monkeypatch.setattr(overlay_module, "show_overlay_noactivate", fake_show)
    monkeypatch.setattr(overlay_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    overlay_module.QtAdviceOverlay._set_visible(dummy, True)
    assert dummy.visible is False
    assert not any(event == "overlay.shown" for event, _ in records)
    assert any(event == "overlay.show_blocked" for event, _ in records)
    # Consecutive re-show after a failed protection attempt retries and only then marks visible.
    overlay_module.QtAdviceOverlay._set_visible(dummy, True)
    assert dummy.visible is True
    assert sum(1 for event, _ in records if event == "overlay.shown") == 1


def test_overlay_hide_failure_is_not_swallowed_and_visible_stays_true(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import overlay as overlay_module

    dummy = SimpleNamespace(
        visible=True, detail_pinned=False, detail_popup=Mock(),
        isVisible=lambda: True, _hide_popup_now=lambda: None,
        hide=Mock(side_effect=RuntimeError("hide failed")),
    )
    with pytest.raises(RuntimeError, match="hide failed"):
        overlay_module.QtAdviceOverlay._set_visible(dummy, False)
    assert dummy.visible is True

    popup = SimpleNamespace(visible=True, isVisible=lambda: True,
                            hide=Mock(side_effect=RuntimeError("popup hide failed")))
    with pytest.raises(RuntimeError, match="popup hide failed"):
        overlay_module.QtDetailPopup.hide_popup(popup)
    assert popup.visible is True


def test_win32_hwnd_signatures_are_64bit_safe_without_overflow():
    import ctypes
    from ctypes import wintypes
    from tft_assistant import capture as cap
    from tft_assistant import single_instance

    real = ctypes.WinDLL("user32", use_last_error=True)
    cap._configure_api(real, cap._USER32_SPECS)
    assert real.GetWindowTextLengthW.argtypes == [wintypes.HWND]
    assert real.GetWindowTextLengthW.restype is ctypes.c_int
    assert real.GetWindowTextW.argtypes == [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    assert real.IsWindowVisible.argtypes == [wintypes.HWND]
    assert real.GetClientRect.argtypes == [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    assert real.GetWindowThreadProcessId.argtypes == [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    assert real.EnumWindows.argtypes[0] is cap._WNDENUMPROC
    assert real.GetForegroundWindow.restype is wintypes.HWND

    # 64-bit HWND values above 2^31 must convert as c_void_p without OverflowError.
    big = 0x0000000180001234
    assert wintypes.HWND(big).value == big
    assert real.GetWindowTextLengthW(wintypes.HWND(big)) == 0
    assert real.GetWindowTextLengthW(big) == 0

    real_single = ctypes.WinDLL("user32", use_last_error=True)
    single_instance._configure_api(real_single, single_instance._USER32_SPECS)
    assert real_single.GetWindowTextLengthW.argtypes == [wintypes.HWND]
    assert real_single.EnumWindows.argtypes[0] is single_instance._WNDENUMPROC
    assert real_single.GetForegroundWindow.restype is wintypes.HWND
    assert real_single.GetWindowTextLengthW(big) == 0


def test_windows_enumeration_passes_64bit_handle_through_callback(monkeypatch):
    from types import SimpleNamespace

    big = 0x0000000180001234
    seen = []

    class FakeUser:
        def EnumWindows(self, callback, lparam):
            seen.append(("enum", type(callback)))
            callback(big, lparam)  # 64-bit HWND above 2^31
            return 1

        def GetWindowTextLengthW(self, hwnd):
            assert isinstance(hwnd, __import__("ctypes").c_void_p)
            assert hwnd.value == big
            seen.append(("length", hwnd.value))
            return 4

        def IsWindowVisible(self, hwnd):
            assert hwnd.value == big
            return 1

        def GetWindowTextW(self, hwnd, buf, length):
            assert hwnd.value == big
            buf.value = "TFT"
            return 4

        def GetClassNameW(self, hwnd, buf, length):
            assert hwnd.value == big
            buf.value = "RiotWindowClass"
            return len(buf.value)

        def GetClientRect(self, hwnd, ptr):
            assert hwnd.value == big
            ptr._obj.right, ptr._obj.bottom = 1920, 1080
            return 1

        def GetWindowThreadProcessId(self, hwnd, ptr):
            assert hwnd.value == big
            return 1

    monkeypatch.delenv("TDE_TW", raising=False)
    monkeypatch.setattr(capture.ctypes, "windll", SimpleNamespace(user32=FakeUser()), raising=False)
    result = capture.windows()
    assert [(w.handle, w.title, w.width, w.height) for w in result] == [(big, "TFT", 1920, 1080)]
    assert ("enum", capture._WNDENUMPROC) in seen
    assert ("length", big) in seen


def test_real_enumwindows_and_single_instance_emit_no_ctypes_overflow_noise():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    code = (
        "from tft_assistant import capture, single_instance\n"
        "windows = capture.windows()\n"
        "assert isinstance(windows, list)\n"
        "assert single_instance.activate_existing_window('__tde_missing_window__') is False\n"
        "print(len(windows))\n"
    )
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=root, capture_output=True, text=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OverflowError" not in proc.stderr
    assert "Exception ignored" not in proc.stderr
    assert int(proc.stdout.strip().splitlines()[-1]) >= 0
