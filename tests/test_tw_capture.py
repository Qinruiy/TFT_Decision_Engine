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
    from types import SimpleNamespace
    from tft_assistant.qt_ui import theme

    user = Mock()
    user.SetWindowDisplayAffinity.return_value = 0
    monkeypatch.setattr(theme.ctypes, "windll", Mock(user32=user), raising=False)
    widget = SimpleNamespace(winId=lambda: 123, excluded_from_capture=True)
    assert theme.apply_overlay_capture_visibility(widget, False) is False
    assert widget.excluded_from_capture is False
    user.SetWindowDisplayAffinity.return_value = 1
    widget.excluded_from_capture = False
    assert theme.apply_overlay_capture_visibility(widget, False) is True
    assert widget.excluded_from_capture is True


def test_recording_mode_restore_failure_warns_and_hides_unprotected_window(monkeypatch):
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    statuses, records = [], []
    overlay, detail, shop = Mock(), Mock(), Mock()
    overlay.detail_popup = detail
    dummy = SimpleNamespace(
        recording_mode=True, overlay_prefs={}, overlay=overlay, shop_highlight=shop,
        _persist_overlay_flags=lambda: None, set_status=statuses.append,
        _hide_unprotected_overlay=lambda widget: app_module.QtApp._hide_unprotected_overlay(dummy, widget),
    )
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
    )
    monkeypatch.setattr(app_module, "set_overlay_allow_capture", lambda value: value)
    monkeypatch.setattr(app_module.debug, "record", lambda *a, **kw: None)
    monkeypatch.setattr(app_module, "apply_overlay_capture_visibility", lambda widget, allow: True)

    app_module.QtApp.set_recording_mode(dummy, False)
    assert statuses and "已恢复" in statuses[-1] and "警告" not in statuses[-1]
    detail.hide_popup.assert_not_called()
    overlay.hide_overlay.assert_not_called()
    shop.hide.assert_not_called()


def test_show_overlay_noactivate_hides_when_capture_protection_fails(monkeypatch):
    from tft_assistant.qt_ui import theme

    widget = Mock()
    widget.isVisible.return_value = False
    widget.excluded_from_capture = True
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setattr(theme, "_OVERLAY_ALLOW_CAPTURE", False)
    monkeypatch.setattr(theme, "configure_overlay_win32", lambda target: (123, False))
    theme.show_overlay_noactivate(widget)
    widget.hide.assert_called_once()
    assert widget.excluded_from_capture is False
