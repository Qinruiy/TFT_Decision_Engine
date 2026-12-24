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
