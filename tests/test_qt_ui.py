"""Automated tests for the PySide6 Frosted Obsidian Glass UI (方案 B)."""
import os
import sys
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from tft_assistant import capture
from tft_assistant.data import DATA
from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
from tft_assistant.qt_ui import theme
from tft_assistant.qt_ui.app import QtApp
from tft_assistant.qt_ui.dialogs import (
    QtAugmentHelperDialog, QtCompDetailDialog, QtDiagnosticsDialog, QtSettingsDialog, QtTimelineDialog,
)
from tft_assistant.qt_ui.theme import APP_QSS
from tft_assistant.qt_ui.widgets import HexBoardWidget
from tft_assistant.hotkeys import load_hotkey_config, save_hotkey_config
from tft_assistant.match_timeline import MatchTimeline
from tft_assistant.overlay_model import flexible_item_slams
from tft_assistant.team_planner import encode_team_code


def _ensure_qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
        app.setStyleSheet(APP_QSS)
    return app


class _AffinityWin32:
    """Small stateful Win32 double matching the strict layered-affinity contract."""

    def __init__(self, exstyle=0x080800A8):
        self.exstyle = exstyle
        self.affinity = 0
        self.set_ok = True
        self.calls = []

    def GetWindowLongPtrW(self, hwnd, index):
        self.calls.append(("get_long", int(index)))
        if index == -20:
            return self.exstyle
        return 0

    def SetWindowLongPtrW(self, hwnd, index, value):
        self.calls.append(("set_long", int(index), int(value)))
        if index == -20:
            previous = self.exstyle
            self.exstyle = int(value) & 0xFFFFFFFF
            return previous
        return 0

    def SetWindowDisplayAffinity(self, hwnd, affinity):
        self.calls.append(("set_aff", int(affinity), self.exstyle & 0x00080000))
        if not self.set_ok or (self.exstyle & 0x00080000):
            return 0
        self.affinity = int(affinity)
        return 1

    def GetWindowDisplayAffinity(self, hwnd, ptr):
        self.calls.append(("get_aff",))
        ptr._obj.value = self.affinity
        return 1


@unittest.skipUnless(sys.platform == "win32", "Win32 display affinity")
class OverlayAffinityTests(unittest.TestCase):
    def setUp(self):
        self.overlay = Mock(excluded_from_capture=False)
        self.overlay.winId.return_value = 123
        self.user = _AffinityWin32(0x080800A8)  # layered, click-through, no focus
        for p in (patch.object(theme, "_USER32", self.user),
                  patch.object(theme, "QWidget"), patch.object(theme, "_OVERLAY_ALLOW_CAPTURE", False)):
            p.start()
            self.addCleanup(p.stop)

    def test_layered_retry_keeps_overlay_visible_during_auto_scan(self):
        hwnd, self.overlay.excluded_from_capture = theme.configure_overlay_win32(self.overlay)
        self.assertEqual(hwnd, 123)
        self.assertTrue(self.overlay.excluded_from_capture)
        self.assertEqual(self.user.affinity, 17)
        self.assertTrue(self.user.exstyle & 0x00080000)
        aff_calls = [c for c in self.user.calls if c[0] == "set_aff"]
        self.assertTrue(aff_calls and all(c[1] == 17 and c[2] == 0 for c in aff_calls))
        app = Mock(closed=False, board_scan_busy=False, recording_mode=False, overlay=self.overlay, session=None)
        with patch.object(capture, "is_foreground", return_value=True), patch.object(capture, "capture"):
            QtApp._capture_board_visible(app, Mock(), Mock(), "auto")
        self.overlay.hide_overlay.assert_not_called()
        app._start_board_scan.assert_called_once()

    def test_failed_retry_restores_window_style_and_invalidates_exclusion(self):
        self.overlay.excluded_from_capture = True
        self.user.set_ok = False
        self.assertFalse(theme.apply_overlay_capture_visibility(self.overlay, False))
        self.assertFalse(self.overlay.excluded_from_capture)
        self.assertTrue(self.user.exstyle & 0x00080000)
        restore_writes = [c for c in self.user.calls if c[0] == "set_long" and c[1] == -20]
        self.assertEqual(restore_writes[-1][2], 0x080800A8)

    def test_recording_mode_can_clear_affinity_after_retry(self):
        self.assertTrue(theme.apply_overlay_capture_visibility(self.overlay, True))
        self.assertFalse(self.overlay.excluded_from_capture)
        self.assertEqual(self.user.affinity, 0)
        aff_calls = [c for c in self.user.calls if c[0] == "set_aff"]
        self.assertTrue(aff_calls and all(c[1] == 0 for c in aff_calls))

    def test_failed_system_call_restores_window_style_and_fails_closed(self):
        self.overlay.excluded_from_capture = True
        self.user.set_ok = False
        self.user.affinity = 0x11
        self.assertFalse(theme.apply_overlay_capture_visibility(self.overlay, False))
        self.assertFalse(self.overlay.excluded_from_capture)
        self.assertTrue(self.user.exstyle & 0x00080000)

    def test_success_does_not_touch_non_layered_style(self):
        user = _AffinityWin32(0x08000088)
        with patch.object(theme, "_USER32", user):
            self.assertTrue(theme.apply_overlay_capture_visibility(self.overlay, False))
        self.assertEqual(user.affinity, 17)
        self.assertFalse(any(c[0] == "set_long" for c in user.calls))


@unittest.skipUnless((DATA / "current.json").exists(), "requires local S19 catalog")
class QtSchemeBTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = _ensure_qapp()
        from tft_assistant.data import DataStore
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(DataStore().load())
        cls._daily_patch = patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False)
        cls._daily_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._daily_patch.stop()

    def test_main_window_f7_overlay_locked_focus_pin_mini_board_and_dialogs(self):
        # A real game window would auto-show the overlay before the first F7.
        with patch.object(capture, "windows", return_value=[]), \
             patch("tft_assistant.qt_ui.overlay.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.overlay.save_overlay_prefs"), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch.object(QtApp, "save_strategy"), \
             patch("tft_assistant.capture.is_foreground", return_value=True):
            win = QtApp(start_hotkeys=False)
            win._auto_timer.stop()
            win._shop_timer.stop()
            win.state.target_comp = None
            try:
                self.assertIsNotNone(win.catalog)
                self.assertTrue(win.quick_lookup.visible_entries)

                # Switch to Academy & back to MetaTFT
                if "academy" in win.quick_lookup.library.available_sources:
                    win.quick_lookup.source_switch.set_value("academy", emit=True)
                    self.qapp.processEvents()
                    self.assertTrue(win.quick_lookup.visible_entries)
                    win.quick_lookup.source_switch.set_value("metatft", emit=True)
                    self.qapp.processEvents()

                # A real TFT window may have triggered auto-show during setup.
                win._close_overlay()
                win.showMinimized()
                self.qapp.processEvents()
                win.toggle_advice_overlay()
                self.qapp.processEvents()
                self.assertTrue(win.overlay.visible)
                self.assertTrue(win.overlay.isVisible())
                self.assertTrue(win.overlay_toggle.isChecked())
                self.assertFalse(win.quick_lookup_overlay.isVisible())
                win.toggle_advice_overlay()
                self.qapp.processEvents()
                self.assertFalse(win.overlay.visible)
                self.assertFalse(win.overlay.isVisible())
                self.assertFalse(win.overlay_toggle.isChecked())
                # Re-enable overlay for subsequent foreground game tests
                win.overlay_toggled(True)
                self.qapp.processEvents()

                # Auto board scan (5s) defaults to enabled on startup
                self.assertTrue(win.auto_board_scan)
                self.assertTrue(win.quick_lookup.auto_scan_toggle.isChecked())

                # Simulate active game window + board scan -> Top 3 -> Locked Focus -> Pin Detail + Mini Hex Board
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)

                sample_scan = {
                    "stage": "3-5", "level": 6, "gold": 54,
                    "equipped_items": ["DA_InfinityEdge"],
                    "inventory_items": ["DA_Component_BFSword", "DA_Component_SparringGloves"],
                    "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_SparringGloves": 1},
                    "traits": [], "recap_units": [], "shop_units": [None] * 5,
                    "summary": "3-5 · 6级 · 54金币", "elapsed_ms": 140.0,
                }
                win._apply_board_scan(sample_scan, win.catalog, restore=False, trigger="import")
                self.qapp.processEvents()
                self.assertTrue(win.overlay.visible)
                self.assertTrue(win.overlay.structured_mode)
                self.assertEqual(win.overlay.hud_label.text(), "3-5")
                self.assertNotIn("级", win.overlay.hud_label.text())
                self.assertNotIn("金", win.overlay.hud_label.text())

                # Lock top comp -> focus mode + pin detail popup
                top_id = win._build_board_overlay_payload()["items"][0]["id"]
                win.set_overlay_lock_comp(top_id)
                self.qapp.processEvents()
                self.assertEqual(win._build_board_overlay_payload()["mode"], "locked")

                win.overlay.toggle_detail_pin()
                self.qapp.processEvents()
                self.assertTrue(win.overlay.detail_pinned)
                self.assertTrue(win.overlay.detail_popup.visible)
                # Switch to final board tab and verify HexBoardWidget renders when available
                win.overlay.detail_popup._switch_board_tab(top_id, "final")
                self.qapp.processEvents()
                boards = win.overlay.detail_popup.findChildren(HexBoardWidget)
                if win._build_board_overlay_payload()["detail"].get("mini_board"):
                    self.assertTrue(boards)

                # Collapse to mini capsule & expand back
                win.overlay.toggle_collapsed()
                self.qapp.processEvents()
                self.assertTrue(win.overlay.collapsed)
                win.overlay.toggle_collapsed()
                self.qapp.processEvents()
                self.assertFalse(win.overlay.collapsed)

                # Unpin hides popup cleanly
                win.overlay.toggle_detail_pin()
                self.qapp.processEvents()
                self.assertFalse(win.overlay.detail_popup.visible)

                # Contested comp exclusion reranks to next best pivot & restores cleanly
                win.set_target_comp(None)
                before_top = win._build_board_overlay_payload()["items"][0]["id"]
                win.toggle_exclude_comp(before_top)
                self.qapp.processEvents()
                after_top = win._build_board_overlay_payload()["items"][0]["id"]
                self.assertNotEqual(before_top, after_top)
                win.clear_excluded_comps()
                self.qapp.processEvents()
                self.assertEqual(win._build_board_overlay_payload()["items"][0]["id"], before_top)

                # Team planner code encoding produces valid 40-char official S19 code
                detail = win._build_board_overlay_payload()["items"][0]["detail"]
                code = detail["team_code"]
                self.assertIsNotNone(code)
                self.assertTrue(code.startswith("02"))
                self.assertTrue(code.endswith("TFTSet19"))
                self.assertEqual(len(code), 2 + 30 + len("TFTSet19"))

                # Flexible item slams & timeline recording
                slams = flexible_item_slams(sample_scan, win.catalog)
                self.assertTrue(slams)
                self.assertGreaterEqual(len(win.timeline.entries), 1)
                win.overlay.reset_position()

                # Auxiliary dialogs instantiate cleanly
                for dlg in (
                    QtCompDetailDialog(win.catalog, top_id),
                    QtAugmentHelperDialog(win.catalog, top_id),
                    QtSettingsDialog(win),
                    QtDiagnosticsDialog(win),
                    QtTimelineDialog(win.timeline),
                ):
                    dlg.close()
                    dlg.deleteLater()
            finally:
                win.close()
                self.qapp.processEvents()

    def test_custom_hotkey_config_and_match_timeline_logic(self):
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "hotkeys.json"
            self.assertEqual(load_hotkey_config(p), {"capture": "F8", "quick_lookup": "F7"})
            save_hotkey_config("F9", "Alt+X", p)
            self.assertEqual(load_hotkey_config(p), {"capture": "F9", "quick_lookup": "Alt+X"})
            # Custom user-entered hotkeys: single symbol, function key, numpad, multi-modifier
            from tft_assistant.hotkeys import hotkey_conflict_warning, parse_hotkey
            self.assertEqual(parse_hotkey("`"), ("`", 0x4000, 0xC0))
            self.assertEqual(parse_hotkey("shift+ctrl+1"), ("Ctrl+Shift+1", 0x4006, 0x31))
            self.assertEqual(parse_hotkey("num5"), ("Num5", 0x4000, 0x65))
            self.assertIsNotNone(hotkey_conflict_warning("D"))
            self.assertIsNone(hotkey_conflict_warning("Alt+D"))
            save_hotkey_config("`", "Ctrl+Shift+1", p)
            self.assertEqual(load_hotkey_config(p), {"capture": "`", "quick_lookup": "Ctrl+Shift+1"})
            with self.assertRaises(ValueError):
                save_hotkey_config("F9", "F9", p)
            with self.assertRaises(ValueError):
                save_hotkey_config("Ctrl", "F7", p)

        # HotkeyRecorderEdit records real Qt key events (including Tab and combos) & cancels on Esc
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QFocusEvent, QKeyEvent
        from tft_assistant.qt_ui.dialogs import HotkeyRecorderEdit
        rec_edit = HotkeyRecorderEdit("F7")
        try:
            rec_edit.focusInEvent(QFocusEvent(QEvent.Type.FocusIn))
            self.assertTrue(rec_edit._recording)
            rec_edit.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_1, Qt.KeyboardModifier.AltModifier))
            self.assertEqual(rec_edit.hotkey_value(), "Alt+1")
            rec_edit.focusInEvent(QFocusEvent(QEvent.Type.FocusIn))
            rec_edit.event(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))
            self.assertEqual(rec_edit.hotkey_value(), "Tab")
            rec_edit.focusInEvent(QFocusEvent(QEvent.Type.FocusIn))
            rec_edit.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
            self.assertEqual(rec_edit.hotkey_value(), "Tab")
        finally:
            rec_edit.deleteLater()

        tl = MatchTimeline()
        tl.record({"stage": "2-1", "level": 4, "gold": 12, "traits": [], "equipped_items": []}, top_comp="护卫 · 凯南")
        # Identical duplicate ignored
        self.assertFalse(tl.record({"stage": "2-1", "level": 4, "gold": 12, "traits": [], "equipped_items": []}, top_comp="护卫 · 凯南"))
        tl.record({"stage": "3-2", "level": 6, "gold": 54, "traits": [], "equipped_items": []}, target_comp="花式射手 · 德莱文")
        summary = tl.summary()
        self.assertEqual((summary["count"], summary["max_gold"], summary["max_level"]), (2, 54, 6))
        self.assertEqual(len(summary["pivots"]), 2)
        self.assertEqual(encode_team_code(["DA_Kennen19", "DA_Gnar19"], 19, hex_map={"DA_Kennen19": "40f", "DA_Gnar19": "402"}),
                         "0240f402" + "000" * 8 + "TFTSet19")

    def test_s19_mechanics_engine_and_toolbox_dialog(self):
        from tft_assistant.s19_mechanics import (
            build_smeech_meta_presets,
            evaluate_board_traits,
            evaluate_collab_group,
            list_unlockable_champions,
            load_s19_mechanics,
            match_collab_groups,
            solve_smeech_unlock,
        )
        from tft_assistant.data import DataStore
        from tft_assistant.qt_ui.s19_tools import QtS19ToolsDialog

        mech = load_s19_mechanics()
        self.assertEqual(mech.get("season"), 19)
        self.assertEqual(len(mech.get("collab_groups") or []), 40)
        self.assertGreaterEqual(len(mech.get("champions") or {}), 94)

        # Unique traits (Garen / Mundo / Zeri) must NOT count toward Smeech 9 non-unique traits
        ev_unique = evaluate_board_traits(["DA_DrMundo19", "DA_Garen19", "DA_Zeri19"], mechanics=mech)
        self.assertGreaterEqual(len(ev_unique["unique_active"]), 3)
        self.assertEqual(ev_unique["smeech_count"], 0)

        # Classical Thresh 8-unit board (without Smeech) -> 1 cheap card immediately unlocks 9/9
        thresh_8 = [
            "DA_Galio19", "DA_Jhin19", "DA_KSante19", "DA_Lucian19",
            "DA_Mel19", "DA_Nasus19", "DA_Thresh19", "DA_Vladimir19",
        ]
        sol = solve_smeech_unlock(thresh_8, level=9, max_solutions=3, mechanics=mech)
        self.assertEqual(sol["status"], "solved")
        self.assertGreaterEqual(len(sol["solutions"]), 1)
        self.assertEqual(sol["solutions"][0]["swap_count"], 0)
        self.assertGreaterEqual(sol["solutions"][0]["total_non_unique"], 9)

        # Emblem bonus reduces missing count
        ev_emb = evaluate_board_traits(thresh_8, emblems={"DA_Hitmaker19": 1}, mechanics=mech)
        self.assertTrue(ev_emb["smeech_ready"])

        # Collab reverse lookup narrows 40 groups -> 1 exact group
        m2 = match_collab_groups(["DA_19_Ahri", "DA_KSante19"], mechanics=mech)
        self.assertEqual(len(m2), 1)
        self.assertEqual(m2[0]["id"], 40)

        store = DataStore()
        catalog = store.load()
        presets = build_smeech_meta_presets(catalog.pack, mechanics=mech)
        self.assertGreaterEqual(len(presets), 5)

        rep = evaluate_collab_group(m2[0]["units"], pack=catalog.pack, mechanics=mech, group_id=40)
        self.assertIn(rep["grade"], ("S", "A", "B"))
        self.assertTrue(rep["team_code"] and rep["team_code"].endswith("TFTSet19"))

        unlocks = list_unlockable_champions(mech, pack=catalog.pack)
        self.assertEqual(len(unlocks), 32)
        self.assertEqual(len(list_unlockable_champions(mech, pack=catalog.pack, cost_filter=7)), 4)
        self.assertTrue(any(u["id"] == "DA_Smeech19" for u in list_unlockable_champions(mech, query="史密奇")))

        # TFT Academy comp names are translated to Simplified Chinese and searchable by both ZH and EN
        from tft_assistant.comp_library import CompLibrary
        acad_lib = CompLibrary(catalog, "academy")
        all_acad = acad_lib.entries(all_comps=True, limit=None)
        self.assertGreaterEqual(len(all_acad), 40)
        self.assertTrue(all(any("\u4e00" <= ch <= "\u9fff" for ch in e["name"]) for e in all_acad))
        self.assertTrue(any(e["name"] == "赌狗贾克斯" for e in acad_lib.entries(query="JAXDD", all_comps=True)))
        self.assertTrue(any(e["name"] == "十人口大成琴女" for e in acad_lib.entries(query="琴女", all_comps=True)))

        # Comp-specific S19 tactical tips cover Illbeats, Mundo contract, and Heartsteel bias
        from tft_assistant.s19_mechanics import build_comp_tactical_tips
        from tft_assistant.board_directions import recommend_directions
        tips = build_comp_tactical_tips(
            ["DA_Illaoi19", "DA_Yuumi19", "DA_DrMundo19", "DA_Sett19", "DA_KSante19", "DA_Aphelios19", "DA_19_Ahri"],
            primary_id="DA_19_Ahri",
            max_tips=5,
        )
        joined_tips = " ".join(tips)
        self.assertIn("大触打击乐", joined_tips)
        self.assertIn("蒙多签约", joined_tips)
        self.assertIn("心之钢心选", joined_tips)

        # Draven reroll board must deduplicate closely related Draven variants, keeping only the highest win-rate one
        draven_scan = {
            "stage": "3-5", "level": 7, "gold": 40,
            "equipped_items": ["DA_GuinsoosRageblade", "DA_InfinityEdge"],
            "inventory_items": [], "inventory_components": {},
            "traits": [{"id": "DA_Trickshot19", "name": "花式射手", "count": 2, "active": True},
                       {"id": "DA_Juggernaut19", "name": "主宰", "count": 2, "active": True}],
            "recap_units": [{"id": "DA_Draven19", "name": "德莱文", "stars": 2, "stars_known": True},
                            {"id": "DA_Braum19", "name": "布隆", "stars": 2, "stars_known": True}],
            "shop_units": [None] * 5,
        }
        rec = recommend_directions(draven_scan, catalog, source="metatft", goal="win", limit=3)
        draven_hits = [c for c in rec["candidates"] if "德莱文" in c["name"]]
        self.assertLessEqual(len(draven_hits), 1)
        if draven_hits:
            self.assertIn("德莱文", draven_hits[0]["name"])
            all_draven = [v for v in rec["by_id"].values() if v.get("primary") == "DA_Draven19"]
            if all_draven:
                best_score = max(v["score"] for v in all_draven)
                viable = [v for v in all_draven if best_score - v["score"] <= 4.5]
                expected_best = max(viable, key=lambda c: (c["strength"], c["win_rate"], c["score"]))
                self.assertEqual(draven_hits[0]["id"], expected_best["id"])

        # QtS19ToolsDialog renders all 3 tabs cleanly and wires live board + collab highlight callback
        hl_calls = []
        dlg = QtS19ToolsDialog(
            catalog,
            get_live_board=lambda: {"units": thresh_8, "level": 9},
            on_set_collab_highlight=lambda units, enabled, gid: hl_calls.append((len(units), enabled, gid)),
        )
        try:
            self.qapp.processEvents()
            self.assertEqual(len(dlg.smeech_board), 8)
            dlg.tab_switch.set_value("collab", emit=True)
            self.qapp.processEvents()
            dlg._toggle_collab_unit("DA_19_Ahri", True)
            dlg._toggle_collab_unit("DA_KSante19", True)
            self.qapp.processEvents()
            self.assertEqual(dlg.active_collab_group_id, 40)
            dlg._toggle_collab_shop_highlight(m2[0]["units"], 40)
            self.assertEqual(hl_calls[-1], (len(m2[0]["units"]), True, 40))

            dlg.tab_switch.set_value("unlocks", emit=True)
            dlg.unlock_search.setText("史密奇")
            self.qapp.processEvents()
        finally:
            dlg.close()
            dlg.deleteLater()
            self.qapp.processEvents()

    def test_calibration_config_and_wizard_dialog(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from PIL import Image
        from tft_assistant.calibration import (
            DEFAULT_CALIBRATION,
            compute_preview_boxes,
            load_calibration,
            reset_calibration,
            save_calibration,
            shop_strip_rect,
        )
        from tft_assistant.qt_ui.calibration_dialog import QtCalibrationDialog

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "calibration.json"
            self.assertEqual(load_calibration(p), DEFAULT_CALIBRATION)
            saved = save_calibration({"shop_dx": 0.02, "shop_w_scale": 1.05, "hud_dy": -0.015}, p)
            self.assertAlmostEqual(saved["shop_dx"], 0.02)
            self.assertAlmostEqual(saved["shop_w_scale"], 1.05)
            self.assertEqual(load_calibration(p)["hud_dy"], -0.015)

            # Out-of-range values are clamped safely
            clamped = save_calibration({"shop_dx": 9.9, "shop_w_scale": 0.1}, p)
            self.assertLessEqual(clamped["shop_dx"], 0.08)
            self.assertGreaterEqual(clamped["shop_w_scale"], 0.85)

            # Shop strip rect shifts with shop_dx and scales with shop_w_scale
            base_rect = shop_strip_rect(0, 0, 1920, 1080, DEFAULT_CALIBRATION)
            shifted_rect = shop_strip_rect(0, 0, 1920, 1080, {"shop_dx": 0.02, "shop_w_scale": 1.05})
            self.assertGreater(shifted_rect[0], base_rect[0])
            self.assertGreater(shifted_rect[2], base_rect[2])

            boxes = compute_preview_boxes(1920, 1080, saved)
            groups = {b["group"] for b in boxes}
            self.assertTrue({"hud", "traits", "shop", "shop_txt", "augment"}.issubset(groups))

            reset_cfg = reset_calibration(p)
            self.assertEqual(reset_cfg, DEFAULT_CALIBRATION)

            # QtCalibrationDialog renders cleanly with an image and slider interaction
            sample_img = Image.new("RGB", (1280, 720), (18, 22, 32))
            with patch("tft_assistant.qt_ui.calibration_dialog.load_calibration", return_value=dict(DEFAULT_CALIBRATION)), \
                 patch("tft_assistant.qt_ui.calibration_dialog.save_calibration", side_effect=lambda cfg: save_calibration(cfg, p)), \
                 patch("tft_assistant.qt_ui.calibration_dialog.reset_calibration", side_effect=lambda: reset_calibration(p)):
                dlg = QtCalibrationDialog(None, initial_image=sample_img)
                try:
                    self.qapp.processEvents()
                    self.assertIn("1280 × 720", dlg.res_label.text())
                    dlg._on_slider_changed("shop_dx", 15)
                    self.assertAlmostEqual(dlg.cfg["shop_dx"], 0.015)
                    dlg._save_and_apply()
                    self.assertAlmostEqual(load_calibration(p)["shop_dx"], 0.015)
                    dlg._reset_defaults()
                    self.assertEqual(dlg.cfg["shop_dx"], 0.0)
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    self.qapp.processEvents()

    def test_overlay_augment_exit_reset_to_initial_and_auto_new_match(self):
        from tft_assistant.qt_ui.app import QtApp, is_new_match_transition

        # 1. Stage transition detector: new match vs normal progression
        self.assertTrue(is_new_match_transition({"stage": "5-2", "level": 8}, {"stage": "1-3", "level": 2}))
        self.assertTrue(is_new_match_transition({"stage": "2-4", "level": 5}, {"stage": "1-1", "level": 1}))
        self.assertTrue(is_new_match_transition({"stage": "3-2", "level": 6}, {"stage": None, "level": 2}))
        self.assertTrue(is_new_match_transition({"stage": "4-1", "level": 7}, {"stage": "2-1", "level": 4}))
        self.assertFalse(is_new_match_transition({"stage": "3-5", "level": 6}, {"stage": "3-6", "level": 6}))
        self.assertFalse(is_new_match_transition({"stage": "2-5", "level": 5}, {"stage": "2-6", "level": 5}))
        self.assertFalse(is_new_match_transition({"stage": "4-2", "level": 8}, {"stage": None, "level": 8}))

        # 2. Live QtApp overlay augment exit + reset button + automatic new match reset
        with patch.object(capture, "windows", return_value=[]), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs", lambda *a, **k: None), \
             patch("tft_assistant.qt_ui.overlay.save_overlay_prefs", lambda *a, **k: None), \
             patch.object(QtApp, "save_strategy", lambda self: None):
            win = QtApp(start_hotkeys=False)
            try:
                # Isolate from any real foreground desktop window so background timers never
                # start a live capture/OCR scan while this UI test asserts button states.
                win._auto_timer.stop()
                win._shop_timer.stop()
                win.auto_board_scan = False
                cat = win.ranking_catalog or win.catalog
                aug_ids = list(cat.entities["augments"].keys())[:3]
                scan = {
                    "stage": "3-2", "level": 6, "gold": 40,
                    "traits": [], "equipped_items": [], "inventory_items": [],
                    "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                    "augment_choices": aug_ids, "elapsed_ms": 120.0,
                }
                win.overlay_enabled = True
                win.overlay_manual_show = True
                win._apply_board_scan(dict(scan), cat, restore=False, trigger="hotkey")
                self.qapp.processEvents()
                self.assertEqual(win.overlay._last_payload.get("mode"), "augments")
                self.assertIsNotNone(win.overlay.reset_btn)

                # Exiting augment view via button returns immediately to comp advice
                win.exit_augment_view()
                self.qapp.processEvents()
                self.assertNotEqual((win.overlay._last_payload or {}).get("mode"), "augments")

                # Re-enter augment view and pick an augment -> also exits augment view automatically
                win._apply_board_scan(dict(scan), cat, restore=False, trigger="hotkey")
                self.assertEqual(win.overlay._last_payload.get("mode"), "augments")
                win.record_owned_augment(aug_ids[0])
                self.qapp.processEvents()
                self.assertIn(aug_ids[0], win.owned_augments)
                self.assertNotEqual((win.overlay._last_payload or {}).get("mode"), "augments")

                # Entering next match (5-2 -> 1-2) auto-clears owned augments & locked target
                first_comp = cat.pack["comps"][0]["id"]
                win.set_target_comp(first_comp)
                win.last_board_scan["stage"] = "5-2"
                win.last_board_scan["level"] = 8
                win._apply_board_scan(
                    {
                        "stage": "1-2", "level": 2, "gold": 4,
                        "traits": [], "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                        "elapsed_ms": 90.0,
                    },
                    cat, restore=False, trigger="auto",
                )
                self.qapp.processEvents()
                self.assertIsNone(win.state.target_comp)
                self.assertEqual(win.owned_augments, [])
                self.assertEqual(win.last_board_scan.get("stage"), "1-2")

                # Mid-match HWND change (fullscreen toggle / reconnect at 3-1 -> 3-2) preserves locked comp!
                win.set_target_comp(first_comp)
                win.last_board_scan["stage"] = "3-1"
                win.last_board_scan["level"] = 5
                win._last_game_hwnd = 11111
                win._handle_game_window_change(22222)
                self.assertEqual(win._last_game_hwnd, 22222)
                self.assertTrue(win._pending_new_hwnd)
                win._apply_board_scan(
                    {
                        "stage": "3-2", "level": 5, "gold": 25,
                        "traits": [], "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                        "elapsed_ms": 80.0,
                    },
                    cat, restore=False, trigger="auto",
                )
                self.assertEqual(win.state.target_comp, first_comp)
                self.assertFalse(win._pending_new_hwnd)

                # New TFT game window handle (HWND change) followed by Stage 1-1 unlocks previous match's locked comp
                win._handle_game_window_change(33333)
                win._apply_board_scan(
                    {
                        "stage": "1-1", "level": 1, "gold": 0,
                        "traits": [], "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                        "elapsed_ms": 80.0,
                    },
                    cat, restore=False, trigger="auto",
                )
                self.assertIsNone(win.state.target_comp)
                self.assertEqual(win._last_game_hwnd, 33333)

                # Returning from post-game lobby gap into Stage 1-1 also unlocks previous locked comp
                win.set_target_comp(first_comp)
                win._saw_lobby_gap = True
                win._apply_board_scan(
                    {
                        "stage": "1-1", "level": 1, "gold": 0,
                        "traits": [], "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                        "elapsed_ms": 80.0,
                    },
                    cat, restore=False, trigger="auto",
                )
                self.assertIsNone(win.state.target_comp)

                # Clicking overlay "重置" restores clean initial non-structured state & unpins popup
                win.overlay.detail_pinned = True
                win.reset_overlay_to_initial()
                self.qapp.processEvents()
                self.assertIsNone(win.last_board_scan)
                self.assertFalse(win.overlay.structured_mode)
                self.assertFalse(win.overlay.detail_pinned)
                self.assertTrue(win.overlay.visible)

                # Locking a comp BEFORE any F8 scan still highlights matching cards via quick PvP shop scan
                target_comp = cat.pack["comps"][0]
                target_unit = target_comp["units"][0]
                win.set_target_comp(target_comp["id"])
                win.shop_scan_results.put((
                    [None, target_unit, None, target_unit, None],
                    ["", cat.name(target_unit), "", cat.name(target_unit), ""],
                    "pvp", 28.0, win.capture_generation, None,
                ))
                win.drain_shop_scan()
                self.assertEqual(win.detected_layout, "pvp")
                self.assertAlmostEqual(win._effective_calibration()["shop_dx"], 0.0)
                # Locking a comp suppresses cross-comp flexible slam recommendations
                win.last_board_scan["inventory_components"] = {"DA_Component_BFSword": 1, "DA_Component_NeedlesslyLargeRod": 1}
                payload = win._build_board_overlay_payload()
                self.assertEqual(payload["mode"], "locked")
                self.assertIsNone(payload["slam_line"])
                self.assertEqual(payload["detail"]["flexible_slams"], [])
                hit_slots = [s["slot"] for s in payload["shop_highlight_slots"]]
                self.assertEqual(hit_slots, [1, 3])
                # Unlocking target comp immediately clears bottom shop highlight frames
                win.set_target_comp(None)
                unlocked_payload = win._build_board_overlay_payload()
                self.assertEqual(unlocked_payload["mode"], "comps")
                self.assertEqual(unlocked_payload["shop_highlight_slots"], [])

                # Tempo plan (leveling/rolling milestones) + 2-1..2-3 Seraphine unlock reminder
                from tft_assistant.overlay_model import (
                    SERAPHINE_ID, build_comp_tempo_plan, seraphine_card_highlight, seraphine_unlock_alert,
                )
                p5 = build_comp_tempo_plan("5级赌狗", "", units=[SERAPHINE_ID], stage="2-2")
                self.assertIn("3-1", p5["roll_line"])
                self.assertIn("萨勒芬妮", p5["seraphine_alert"])
                self.assertIn("4 次", p5["seraphine_alert"])
                p8 = build_comp_tempo_plan("速8", "", units=["DA_19_Ahri"], stage="2-2")
                self.assertIn("4-1", p8["level_line"])
                self.assertIsNone(p8["seraphine_alert"])
                self.assertIsNone(seraphine_unlock_alert("2-5", [SERAPHINE_ID]))
                self.assertIn("最后机会", seraphine_unlock_alert("2-3", [SERAPHINE_ID]))
                # Compact overlay entry highlight: 2-1/2-2 gold, 2-3 rank #1 red, 2-3 non-#1 gold
                self.assertEqual(seraphine_card_highlight("2-1", [SERAPHINE_ID], is_rank_one=True)["tone"], "gold")
                self.assertEqual(seraphine_card_highlight("2-2", [SERAPHINE_ID], is_rank_one=False)["tone"], "gold")
                self.assertEqual(seraphine_card_highlight("2-3", [SERAPHINE_ID], is_rank_one=True)["tone"], "red")
                self.assertEqual(seraphine_card_highlight("2-3", [SERAPHINE_ID], is_rank_one=False)["tone"], "gold")
                self.assertIsNone(seraphine_card_highlight("2-4", [SERAPHINE_ID], is_rank_one=True))

                # SingleInstanceGuard blocks a second instance and re-allows after release
                import uuid
                from tft_assistant.single_instance import SingleInstanceGuard
                mname = f"Local\\TDE_Test_SingleInstance_{uuid.uuid4().hex}"
                g1, g2, g3 = SingleInstanceGuard(mname), SingleInstanceGuard(mname), SingleInstanceGuard(mname)
                try:
                    self.assertTrue(g1.acquire())
                    self.assertFalse(g2.acquire())
                    g1.release()
                    self.assertTrue(g3.acquire())
                finally:
                    g1.release()
                    g2.release()
                    g3.release()

                # BoardScanStabilizer preserves occluded items/units across combat VFX drops
                from tft_assistant.board_directions import BoardScanStabilizer, DirectionStabilizer
                stab = BoardScanStabilizer()
                f1 = stab.stabilize({
                    "stage": "3-5", "level": 6, "gold": 40,
                    "equipped_items": ["DA_InfinityEdge", "DA_GuinsoosRageblade"],
                    "recap_units": [{"id": "DA_Draven19", "name": "德莱文"}],
                    "traits": [{"id": "DA_Trickshot19", "name": "花式射手", "active": True},
                               {"id": "DA_Juggernaut19", "name": "主宰", "active": True}],
                }, now_ts=100.0)
                f2 = stab.stabilize({
                    "stage": None, "level": None, "gold": None,
                    "equipped_items": [], "recap_units": [], "traits": [],
                }, now_ts=105.0)
                self.assertEqual(f2["stage"], "3-5")
                self.assertEqual(len(f2["equipped_items"]), 2)
                self.assertEqual(len(f2["recap_units"]), 1)
                self.assertEqual(len(f2["traits"]), 2)

                # DirectionStabilizer holds #1 against narrow noise, switches on 2-frame confirm or >=4pt jump
                dstab = DirectionStabilizer(switch_margin=4.0, confirm_frames=2)
                c_a = {"id": "A", "name": "阵A", "score": 50.0}
                c_b_small = {"id": "B", "name": "阵B", "score": 52.0}
                c_b_big = {"id": "B", "name": "阵B", "score": 56.0}
                r0 = dstab.apply({"candidates": [c_a, {"id": "B", "name": "阵B", "score": 48.0}], "by_id": {"A": c_a}})
                self.assertEqual(r0["candidates"][0]["id"], "A")
                # Frame 1 narrow lead (+2pt < 4pt): holds A at #1
                r1 = dstab.apply({"candidates": [c_b_small, c_a], "by_id": {"A": c_a, "B": c_b_small}})
                self.assertEqual(r1["candidates"][0]["id"], "A")
                # Frame 2 consecutive lead: smoothly switches to B
                r2 = dstab.apply({"candidates": [c_b_small, c_a], "by_id": {"A": c_a, "B": c_b_small}})
                self.assertEqual(r2["candidates"][0]["id"], "B")
                # Reset & test immediate switch on clear >=4pt breakout
                dstab.reset()
                dstab.apply({"candidates": [c_a], "by_id": {"A": c_a}})
                r3 = dstab.apply({"candidates": [c_b_big, c_a], "by_id": {"A": c_a, "B": c_b_big}})
                self.assertEqual(r3["candidates"][0]["id"], "B")

                # 1) Early-game transition/item-holder shop highlights (Stages 1-3 cyan "early", auto-off at Stage 4+)
                from tft_assistant.comp_library import CompLibrary
                from tft_assistant.overlay_model import (
                    build_late_cap_and_emblem_hint, build_overlay_payload, gear_alternatives, resolve_early_board,
                )
                lib_mt = CompLibrary(cat, "metatft")
                early_cid = None
                early_only_uid = None
                final_uid = None
                for cid in lib_mt.comps:
                    det = lib_mt.details(cid)
                    eb = resolve_early_board(det, cat)
                    if not eb or not eb.get("early_units"):
                        continue
                    roster_ids = {u["id"] for u in det.get("units") or [] if u.get("id")}
                    non_final = [u["id"] for u in eb["early_units"] if u["id"] not in roster_ids]
                    if non_final and roster_ids:
                        early_cid = cid
                        early_only_uid = non_final[0]
                        final_uid = next(iter(roster_ids))
                        break
                self.assertIsNotNone(early_cid)
                p_stage2 = build_overlay_payload(
                    {"stage": "2-2", "shop_units": [early_only_uid, final_uid, None, None, None]},
                    cat, target_comp=early_cid, library=lib_mt,
                )
                self.assertEqual(p_stage2["mode"], "locked")
                by_slot2 = {s["slot"]: s for s in p_stage2["shop_highlight_slots"]}
                self.assertEqual(by_slot2[0]["style"], "early")
                self.assertIn(by_slot2[1]["style"], ("core", "priority"))
                self.assertIn("(打工)", p_stage2["shop_line"])
                p_stage4 = build_overlay_payload(
                    {"stage": "4-1", "shop_units": [early_only_uid, final_uid, None, None, None]},
                    cat, target_comp=early_cid, library=lib_mt,
                )
                by_slot4 = {s["slot"]: s for s in p_stage4["shop_highlight_slots"]}
                self.assertNotIn(0, by_slot4)
                self.assertIn(1, by_slot4)

                # 2) Core gear alternatives & Level-9/10 cap-out + emblem holder advice
                det_any = p_stage2["detail"]
                self.assertTrue(det_any["gear"])
                g0 = det_any["gear"][0]
                prim_ids = {it["id"] for it in g0["items"]}
                for alt in g0.get("alternatives") or []:
                    self.assertNotIn(alt["id"], prim_ids)
                self.assertIn("人口补强", det_any["late_cap"]["cap_line"])
                self.assertIn("转职去向", det_any["late_cap"]["emblem_line"])
                # 9-unit full roster (e.g. 431001 Pentakill Mordekaiser) must label "10人口补强" and not suggest non-breakpoint Vi
                det_9 = lib_mt.details("431001")
                lc_9 = build_late_cap_and_emblem_hint(det_9, det_9.get("units"), None, None, None, cat)
                self.assertTrue(lc_9["cap_line"].startswith("10人口补强"))
                self.assertNotIn("蔚", lc_9["cap_line"])
                # 6 Ocean Song with a redundant low-cost Ocean Song filler (431006) surfaces a clear flex_swap_line note
                det_os = lib_mt.details("431006")
                lc_os = build_late_cap_and_emblem_hint(det_os, det_os.get("units"), None, None, None, cat)
                flex_line = lc_os.get("flex_swap_line") or ""
                self.assertIn("可换挂件位", flex_line)
                self.assertIn("6 海之歌", flex_line)

                # 3) Dark bought-out shop strip cleanly returns [None]*5 in pure PvP single-path mode
                from PIL import Image
                from tft_assistant.board_scanner import FastBoardScanner
                dark_strip = Image.new("RGB", (600, 120), (8, 10, 14))
                scanner = FastBoardScanner(cat)
                empty_res = scanner.scan_shop_strip(dark_strip, (2560, 1440), (0.23, 0.875, 0.84, 0.998))
                self.assertEqual(empty_res["shop_units"], [None, None, None, None, None])
                self.assertEqual(empty_res["layout"], "pvp")

                # 4) Dead game HWND triggers automatic window refresh in auto_tick even with auto_board_scan=False
                win.auto_board_scan = False
                win._last_window_refresh = 0.0
                with patch("tft_assistant.capture.is_alive", return_value=False), \
                     patch.object(win, "refresh_windows") as mock_refresh:
                    win.auto_tick()
                    mock_refresh.assert_called_once()

                # 5) Match-level equipped item persistence across >30s combat/carousel occlusion + carousel deduction
                from tft_assistant.overlay_model import craftable_and_carousel
                stab_eq = BoardScanStabilizer()
                ie_id = cat.resolve("无尽之刃", "items")
                shojin_id = cat.resolve("朔极之矛", "items")
                self.assertTrue(ie_id and shojin_id)
                stab_eq.stabilize({"stage": "3-5", "equipped_items": [ie_id, shojin_id]}, now_ts=100.0)
                # 45 seconds later during combat/carousel, raw scan sees 0 equipped items -> still retained!
                after_occ = stab_eq.stabilize({"stage": "3-6", "equipped_items": []}, now_ts=145.0)
                self.assertEqual(set(after_occ["equipped_items"]), {ie_id, shojin_id})
                # New match reset clears persisted equipped items cleanly
                stab_eq.reset()
                after_reset = stab_eq.stabilize({"stage": "1-2", "equipped_items": []}, now_ts=200.0)
                self.assertEqual(after_reset["equipped_items"], [])

                # Deducting owned IE + Shojin removes them from missing_items & updates carousel priorities + owned_items_line
                draven_cid = next((cid for cid, e in lib_mt._entries.items() if "德莱文" in e["name"]), None)
                if draven_cid:
                    draven_det = lib_mt.details(draven_cid)
                    h_empty = craftable_and_carousel({}, draven_det, cat)
                    h_owned = craftable_and_carousel({"equipped_items": [ie_id, shojin_id]}, draven_det, cat)
                    missing_ids_owned = [m["id"] for m in h_owned["missing_items"]]
                    self.assertNotIn(ie_id, missing_ids_owned)
                    self.assertNotIn(shojin_id, missing_ids_owned)
                    self.assertIn("无尽之刃", h_owned["owned_finished"])
                    self.assertIn("朔极之矛", h_owned["owned_finished"])
                    self.assertLess(len(h_owned["missing_items"]), len(h_empty["missing_items"]))
                    p_draven = build_overlay_payload(
                        {"stage": "3-5", "equipped_items": [ie_id, shojin_id]},
                        cat, target_comp=draven_cid, library=lib_mt,
                    )
                    self.assertNotIn("owned_items_line", p_draven)
                    self.assertNotIn("无尽之刃", p_draven["missing_gear_line"])
                    self.assertNotIn("朔极之矛", p_draven["missing_gear_line"])
                    self.assertTrue(p_draven["carousel_line"].startswith("选秀抢："))

                    # Stage 5-1+ switches carousel advice from raw components to completed items / emblems
                    p_stage5 = build_overlay_payload(
                        {"stage": "5-1", "equipped_items": [ie_id, shojin_id]},
                        cat, target_comp=draven_cid, library=lib_mt,
                    )
                    self.assertTrue(p_stage5["carousel_line"].startswith("选秀抢成装："))
                    self.assertNotIn("无尽之刃", p_stage5["carousel_line"])
                    self.assertNotIn("朔极之矛", p_stage5["carousel_line"])
                    self.assertEqual(p_stage5["detail"]["carousel_mode"], "completed")
                    for c_item in p_stage5["detail"]["carousel_components"]:
                        self.assertNotIn("Component_", c_item.get("id", ""))

                # 6) Default overlay position leaves room on the RIGHT for DetailPopup (so expanding never covers the board)
                from PySide6.QtCore import QRect
                from tft_assistant.qt_ui.overlay import (
                    DETAIL_POPUP_WIDTH, OVERLAY_RICH_WIDTH, _default_overlay_pos,
                )
                for sw, sh in ((1920, 1040), (2560, 1392)):
                    dx, dy = _default_overlay_pos(QRect(0, 0, sw, sh))
                    self.assertGreater(dx, sw * 0.5)
                    self.assertLessEqual(dx + OVERLAY_RICH_WIDTH + 10 + DETAIL_POPUP_WIDTH, sw - 8)
                    self.assertGreaterEqual(dy, 56)

                # 7) Progress-aware early transition taper (6-lv reroll off at 3-3+, formed board off, half-formed trims to holders)
                from tft_assistant.overlay_model import early_transition_policy
                sample_eb = {
                    "early_units": [{"id": "U_E1"}, {"id": "U_E2"}],
                    "item_holders": [{"id": "U_E1"}],
                }
                sample_units = [{"id": f"U_F{i}"} for i in range(8)]
                sample_det = {"traits": ["护卫", "电子舞曲", "心之钢", "法师"]}
                # 6-lv reroll: 2-2 shows early; 3-3 hides early automatically
                ids_22, tab_22 = early_transition_policy(
                    {"stage": "2-2", "level": 4}, sample_det,
                    units=sample_units, carry_id="U_F0", tank_id="U_F1",
                    early_board=sample_eb, pace_badge="6级赌狗",
                )
                self.assertEqual(ids_22, ["U_E1", "U_E2"])
                self.assertTrue(tab_22)
                ids_33, tab_33 = early_transition_policy(
                    {"stage": "3-3", "level": 6}, sample_det,
                    units=sample_units, carry_id="U_F0", tank_id="U_F1",
                    early_board=sample_eb, pace_badge="6级赌狗",
                )
                self.assertEqual(ids_33, [])
                self.assertFalse(tab_33)
                # Fast-8 at 3-2: half-formed (2 matched traits) trims to item holder only; formed (4 units or 3 traits) turns off
                ids_half, tab_half = early_transition_policy(
                    {"stage": "3-2", "level": 6, "traits": [{"name": "护卫", "active": True, "count": 2}, {"name": "法师", "active": True, "count": 2}]},
                    sample_det, units=sample_units, carry_id="U_F0", tank_id="U_F1",
                    early_board=sample_eb, pace_badge="速8",
                )
                self.assertEqual(ids_half, ["U_E1"])
                self.assertFalse(tab_half)
                ids_formed, tab_formed = early_transition_policy(
                    {"stage": "3-2", "level": 6, "recap_units": [{"id": "U_F0"}, {"id": "U_F1"}, {"id": "U_F2"}, {"id": "U_F3"}]},
                    sample_det, units=sample_units, carry_id="U_F0", tank_id="U_F1",
                    early_board=sample_eb, pace_badge="速8",
                )
                self.assertEqual(ids_formed, [])
                self.assertFalse(tab_formed)

                # 8) Combat phase never dims roster portraits; dimming only applies in prep phase
                from PIL import ImageDraw
                from tft_assistant.visual_attributes import has_enemy_healthbars
                from tft_assistant.qt_ui.widgets import ChampionPortrait
                prep_img = Image.new("RGB", (1280, 720), (30, 40, 55))
                self.assertFalse(has_enemy_healthbars(prep_img))
                combat_img = prep_img.copy()
                dr = ImageDraw.Draw(combat_img)
                # Dark frame + crimson enemy HP bar on board
                dr.rectangle([420, 220, 480, 230], fill=(15, 15, 18))
                dr.rectangle([422, 222, 478, 227], fill=(225, 35, 35))
                self.assertTrue(has_enemy_healthbars(combat_img))

                cstab = BoardScanStabilizer()
                cstab.stabilize({"stage": "3-5", "in_combat": False, "recap_units": [{"id": "U1"}, {"id": "U2"}]}, now_ts=10.0)
                mid_c = cstab.stabilize({"stage": "3-5", "in_combat": True, "recap_units": [{"id": "U1"}]}, now_ts=15.0)
                self.assertTrue(mid_c["in_combat"])
                self.assertEqual({u["id"] for u in mid_c["recap_units"]}, {"U1", "U2"})
                # Tail of same stage combat (enemies just died) stays latched in_combat=True
                tail_c = cstab.stabilize({"stage": "3-5", "in_combat": False, "recap_units": [{"id": "U1"}]}, now_ts=20.0)
                self.assertTrue(tail_c["in_combat"])
                # Next round (3-6) resets to prep cleanly
                next_prep = cstab.stabilize({"stage": "3-6", "in_combat": False, "recap_units": [{"id": "U1"}]}, now_ts=26.0)
                self.assertFalse(next_prep["in_combat"])

                # Locked overlay dims unowned units in prep, never dims during combat
                first_cid = next(iter(lib_mt.comps))
                first_u0 = lib_mt.details(first_cid)["units"][0]["id"]
                p_prep = build_overlay_payload(
                    {"stage": "3-5", "in_combat": False, "recap_units": [{"id": first_u0}]},
                    cat, target_comp=first_cid, library=lib_mt,
                )
                p_combat = build_overlay_payload(
                    {"stage": "3-5", "in_combat": True, "recap_units": [{"id": first_u0}]},
                    cat, target_comp=first_cid, library=lib_mt,
                )
                self.assertFalse(p_prep["in_combat"])
                self.assertTrue(p_combat["in_combat"])
                win._drain_timer.stop()
                win.overlay.update_structured(p_combat, True, catalog=cat)
                self.qapp.processEvents()
                combat_portraits = win.overlay.structured_container.findChildren(ChampionPortrait)
                self.assertTrue(combat_portraits)
                self.assertTrue(all(not cp.dim for cp in combat_portraits))
                win.overlay.update_structured(p_prep, True, catalog=cat)
                self.qapp.processEvents()
                prep_portraits = win.overlay.structured_container.findChildren(ChampionPortrait)
                self.assertTrue(any(cp.dim for cp in prep_portraits))

                # 9) Normal/Radiant sibling item icons never sabotage margin (e.g. Jeweled Gauntlet)
                from tft_assistant.comp_library import core_gear
                from tft_assistant.visual_attributes import ItemIcons, base_item_id
                icons = ItemIcons(cat)
                jg_id = cat.resolve("珠光护手", "items")
                jg_rad_id = jg_id + "Radiant"
                self.assertEqual(base_item_id(jg_rad_id), jg_id)
                jg_pixels = next(px for iid, px in icons.templates if iid == jg_id)
                canvas = Image.new("RGB", (600, 400), (20, 24, 30))
                # Downscale to real in-game 26x26 size and paste with 1px inner crop simulation
                icon_small = Image.fromarray(jg_pixels).crop((2, 2, 30, 30)).resize((26, 26))
                canvas.paste(icon_small, (200, 150))
                jg_res = icons.identify(canvas, [200/600*1000, 150/400*1000, 226/600*1000, 176/400*1000])
                self.assertEqual(jg_res["status"], "matched")
                self.assertEqual(base_item_id(jg_res["id"]), jg_id)
                self.assertGreater(jg_res["margin"], 0.15)
                # Owning either normal or Radiant Jeweled Gauntlet deducts Jeweled Gauntlet from missing_items
                jg_cid = next(
                    (cid for cid in lib_mt.comps
                     if any(it.get("id") == jg_id for _, g in core_gear(lib_mt.details(cid).get("gear") or []) for it in (g.get("summary") or [])[:3])),
                    None,
                )
                if jg_cid:
                    jg_det = lib_mt.details(jg_cid)
                    h_rad = craftable_and_carousel({"equipped_items": [jg_rad_id]}, jg_det, cat)
                    self.assertNotIn(jg_id, [m["id"] for m in h_rad["missing_items"]])

                # 10) Utility-item deduplication & Malzahar Baron Nashor cap hint
                if "431017" in lib_mt.comps:
                    malz_det = lib_mt.details("431017")
                    alune_g = next((g for g in malz_det["gear"] if g["unit"]["id"] == "DA_Alune19"), None)
                    ekko_g = next((g for g in malz_det["gear"] if g["unit"]["id"] == "DA_Ekko19"), None)
                    if alune_g:
                        self.assertNotIn("DA_VoidStaff", [i["id"] for i in alune_g["summary"]])
                    if ekko_g:
                        # Wound already on Alune's Morellonomicon -> Ekko skips duplicate Sunfire Cape;
                        # Pure magic-damage comp -> Ekko must NEVER recommend Evenshroud (armor Sunder)
                        self.assertNotIn("DA_SunfireCape", [i["id"] for i in ekko_g["summary"]])
                        self.assertNotIn("DA_Evenshroud", [i["id"] for i in ekko_g["summary"]])
                        self.assertNotIn("DA_Evenshroud", [i["id"] for i in ekko_g["choices"]])
                if "431010" in lib_mt.comps:
                    # Physical carry comp (Qiyana) keeps Evenshroud on frontline tank Gragas
                    qiyana_det = lib_mt.details("431010")
                    gragas_g = next((g for g in qiyana_det["gear"] if g["unit"]["id"] == "DA_Gragas19"), None)
                    if gragas_g:
                        self.assertIn("DA_Evenshroud", [i["id"] for i in gragas_g["summary"]])
                    p_malz = build_overlay_payload({"stage": "3-5"}, cat, target_comp="431017", library=lib_mt)
                    self.assertIn("纳什男爵", p_malz["detail"]["late_cap"]["cap_line"])
                    self.assertTrue(any("纳什男爵" in t and "魔抗击碎" in t for t in p_malz["detail"]["tactical_tips"]))

                # 11) Custom recommendation pool: persistence, strict filtering, overlay footer, and QtCompPoolDialog
                import tempfile
                from pathlib import Path
                from tft_assistant.board_directions import recommend_directions
                from tft_assistant.overlay_model import active_pool_ids, load_comp_pool, save_comp_pool
                from tft_assistant.qt_ui.dialogs import QtCompPoolDialog
                mt_ids = [str(e["id"]) for e in lib_mt.entries("win", limit=5)]
                subset = mt_ids[2:4]
                with tempfile.TemporaryDirectory() as tmpdir:
                    pool_file = Path(tmpdir) / "comp_pool.json"
                    save_comp_pool({"enabled": True, "season": cat.season, "metatft": subset, "academy": []}, path=pool_file)
                    loaded_pool = load_comp_pool(path=pool_file, season=cat.season)
                    self.assertTrue(loaded_pool["enabled"])
                    self.assertEqual(loaded_pool["metatft"], subset)
                    self.assertEqual(active_pool_ids(loaded_pool, "metatft", cat), subset)
                    # Different season resets cleanly
                    self.assertFalse(load_comp_pool(path=pool_file, season=999)["enabled"])

                rec_pool = recommend_directions({"stage": "3-2"}, cat, source="metatft", goal="win", limit=5, allowed_comps=subset)
                self.assertTrue(rec_pool["candidates"])
                self.assertTrue(all(str(c["id"]) in set(subset) for c in rec_pool["candidates"]))
                p_pool = build_overlay_payload({"stage": "3-2"}, cat, source="metatft", allowed_comps=subset, library=lib_mt)
                self.assertEqual(p_pool["pool_count"], len(subset))
                self.assertIn(f"自定义池 {len(subset)} 套", p_pool["footer"])
                self.assertTrue(all(str(it["id"]) in set(subset) for it in p_pool["items"]))

                # Dialog preset & save callback test
                saved_holder = []
                dlg = QtCompPoolDialog(cat, {"enabled": False, "season": cat.season, "metatft": [], "academy": []},
                                       on_save=lambda p: saved_holder.append(p))
                dlg._apply_preset("win", 10)
                self.assertTrue(dlg.enabled)
                self.assertEqual(len(dlg.selected["metatft"]), 10)
                dlg._save_and_close()
                self.assertEqual(len(saved_holder), 1)
                self.assertEqual(len(saved_holder[0]["metatft"]), 10)
                dlg.close()

                # QtApp quick toggle adds/removes without mutating real config file
                with patch("tft_assistant.qt_ui.app.save_comp_pool", side_effect=lambda p: p):
                    win.apply_comp_pool({"enabled": False, "season": cat.season, "metatft": [], "academy": []})
                    win.toggle_pool_comp(subset[0], "metatft")
                    self.assertTrue(win.comp_pool["enabled"])
                    self.assertIn(subset[0], win.comp_pool["metatft"])
                    expected_pool = "推薦池 (1)" if os.getenv('TDE_TW') == '1' else "推荐池 (1)"
                    self.assertIn(expected_pool, win.pool_button.text())
                    win.toggle_pool_comp(subset[0], "metatft")
                    self.assertNotIn(subset[0], win.comp_pool["metatft"])

                # 12) Carry-weighted carousel (2.2x + pair bonus) & Reforger unneeded-component advice
                if draven_cid:
                    # Dynamically read Draven's top-3 core items from current snapshot so daily meta shifts never break the test
                    dr_carry_items = [it["id"] for it in (draven_det["gear"][0]["summary"] or [])[:3]]
                    recipes_map = (cat.pack.get("academy") or {}).get("recipes") or cat.pack.get("recipes", {})
                    if len(dr_carry_items) == 3 and len(recipes_map.get(dr_carry_items[2]) or ()) == 2:
                        c_pair = list(recipes_map[dr_carry_items[2]])
                        h_cw = craftable_and_carousel({"stage": "3-5", "equipped_items": dr_carry_items[:2]}, draven_det, cat)
                        top2_ids = [c["id"] for c in h_cw["carousel_components"][:2]]
                        self.assertTrue(set(c_pair).issubset(set(top2_ids)))
                        # Holding one half on bench gives the other half the pair-completion boost -> strict #1!
                        h_pair = craftable_and_carousel(
                            {"stage": "3-5", "equipped_items": dr_carry_items[:2],
                             "inventory_components": {c_pair[1]: 1}},
                            draven_det, cat,
                        )
                        self.assertEqual(h_pair["carousel_components"][0]["id"], c_pair[0])
                    # When Draven already finished all 3 core items and bench has RecurveBow + Reforger,
                    # Reforger advice must flag that secondary carry Kai'Sa still uses RecurveBow for Guinsoo!
                    h_ov_ref = craftable_and_carousel(
                        {"stage": "4-1", "has_reforger": True,
                         "equipped_items": dr_carry_items,
                         "inventory_components": {"DA_Component_RecurveBow": 1}},
                        draven_det, cat,
                    )
                    self.assertIsNotNone(h_ov_ref["reforge_line"])
                    self.assertIn("反曲之弓", h_ov_ref["reforge_line"])
                    self.assertIn("副C", h_ov_ref["reforge_line"])
                    self.assertIn("抢战力可敲", h_ov_ref["reforge_line"])

                if "431017" in lib_mt.comps:
                    malz_det = lib_mt.details("431017")
                    # Without Reforger -> no reforge hint
                    h_noref = craftable_and_carousel(
                        {"stage": "3-2", "has_reforger": False,
                         "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_Spatula": 1}},
                        malz_det, cat,
                    )
                    self.assertIsNone(h_noref["reforge_line"])
                    # With Reforger -> recommends reforging unneeded BFSword, never Spatula
                    h_ref = craftable_and_carousel(
                        {"stage": "3-2", "has_reforger": True,
                         "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_Spatula": 1}},
                        malz_det, cat,
                    )
                    self.assertIsNotNone(h_ref["reforge_line"])
                    self.assertIn("暴风大剑", h_ref["reforge_line"])
                    self.assertNotIn("金铲铲", h_ref["reforge_line"])
                    self.assertIn("%", h_ref["reforge_line"])
                    # Malzahar bridges Academy Malzahar Prodigy (#1 Gargoyle) -> balanced Frontline+Carry mode
                    self.assertEqual(h_ref["priority_mode"], "balanced")
                    self.assertEqual(h_ref["carousel_label"], "选秀抢（前排+主C）")

                if "431004" in lib_mt.comps:
                    # Classical Thresh: Thresh 95% > Jhin 92% + Academy #1 Gargoyle -> tank_first priority
                    thresh_det = lib_mt.details("431004")
                    h_th = craftable_and_carousel({"stage": "2-4"}, thresh_det, cat)
                    self.assertEqual(h_th["priority_mode"], "tank_first")
                    self.assertEqual(h_th["carousel_label"], "选秀抢（主坦优先）")
                    self.assertEqual(h_th["carousel_components"][0]["id"], "DA_Component_ChainVest")
                    # Paired alternatives explicitly map each substitute to the exact core item it replaces
                    p_th = build_overlay_payload({"stage": "3-5"}, cat, target_comp="431004")
                    tank_gear = next(g for g in p_th["detail"]["gear"] if g["role"] == "主坦")
                    alt_by_id = {a["id"]: a for a in tank_gear["alternatives"]}
                    self.assertTrue(alt_by_id)
                    for a in alt_by_id.values():
                        self.assertTrue(a.get("replaces_id"))
                        self.assertTrue(a.get("replaces_name"))
                    if "DA_WarmogsArmor" in alt_by_id:
                        self.assertEqual(alt_by_id["DA_WarmogsArmor"]["replaces_id"], "DA_SpiritVisage")
                    if "DA_DragonsClaw" in alt_by_id:
                        self.assertEqual(alt_by_id["DA_DragonsClaw"]["replaces_id"], "DA_GargoyleStoneplate")
                    # Unique irreplaceable core protection: IE on Jhin must NOT be replaced by Deathblade/GiantSlayer/Flail
                    carry_gear = next(g for g in p_th["detail"]["gear"] if g["role"] == "主C")
                    self.assertTrue(all(a["replaces_id"] != "DA_InfinityEdge" for a in carry_gear["alternatives"]))
                    ie_item = next((i for i in carry_gear["items"] if i["id"] == "DA_InfinityEdge"), None)
                    self.assertTrue(ie_item and "技能暴击" in (ie_item.get("core_note") or ""))
                    # On Malzahar, Sunfire Cape must replace Crownguard/HP slot rather than Gargoyle Stoneplate,
                    # and Jeweled Gauntlet must never be replaced by Gunblade/Archangel/GiantSlayer
                    p_mz = build_overlay_payload({"stage": "3-5"}, cat, target_comp="431017")
                    mz_carry = next(g for g in p_mz["detail"]["gear"] if g["role"] == "主C")
                    mz_tank = next(g for g in p_mz["detail"]["gear"] if g["role"] == "主坦")
                    self.assertTrue(all(a["replaces_id"] != "DA_JeweledGauntlet" for a in mz_carry["alternatives"]))
                    self.assertTrue(all(
                        a["replaces_id"] != "DA_GargoyleStoneplate"
                        for a in mz_tank["alternatives"] if a["id"] in ("DA_SunfireCape", "DA_WarmogsArmor")
                    ))

                # 13) Custom composition editor: hex board placement/swap, equipment, notes, persistence & locked overlay
                from tft_assistant.custom_comps import (
                    clone_from_existing_comp, delete_custom_comp, load_custom_comps, upsert_custom_comp,
                )
                from tft_assistant.qt_ui.custom_comp_editor import QtCustomCompEditorDialog
                sample_draft = clone_from_existing_comp(cat, draven_cid or mt_ids[0], source="metatft")
                self.assertTrue(sample_draft["position_units"])
                self.assertTrue(sample_draft["id"].startswith("custom:"))

                ed = QtCustomCompEditorDialog(cat)
                # Skip dual-form Akali duplicate so u_ids[1] (core) and u_ids[2] (early) are distinct shop cards.
                u_ids = [u for u in cat.entities["champions"].keys() if u != "DA_Akali_TrueDamage19"][:3]
                idx0 = ed.board.place_champion(u_ids[0], preferred_index=21)
                idx1 = ed.board.place_champion(u_ids[1], preferred_index=3)
                self.assertEqual((idx0, idx1), (21, 3))
                # Swap/move unit on hex board
                ed.board._move_or_swap(21, 25)
                self.assertIn(25, ed.board.cells)
                self.assertNotIn(21, ed.board.cells)
                # Star toggle & item equip/remove on selected unit
                ed._toggle_selected_star(True)
                self.assertEqual(ed.board.cells[25]["stars"], 3)
                ed._equip_item_on_selected(ie_id)
                ed._equip_item_on_selected(shojin_id)
                self.assertEqual(ed.board.cells[25]["items"], [ie_id, shojin_id])
                ed._remove_item_from_selected(1)
                self.assertEqual(ed.board.cells[25]["items"], [ie_id])
                ed._toggle_early_unit(u_ids[2])
                ed.name_input.setText("测试自建阵容")
                ed.pace_combo.setCurrentText("6级赌狗")
                ed.tempo_input.setText("3-2拉6慢D追三星")
                ed.notes_edit.setPlainText("前期连胜过渡，装备优先给主C。")
                built = ed.build_payload()
                ed.close()
                self.assertEqual(built["name"], "测试自建阵容")
                self.assertEqual(built["pace_badge"], "6级赌狗")
                self.assertEqual(built["tempo_note"], "3-2拉6慢D追三星")
                self.assertEqual(built["builds"][0]["items"], [ie_id])

                with tempfile.TemporaryDirectory() as tmpdir:
                    cpath = Path(tmpdir) / "custom_comps.json"
                    saved = upsert_custom_comp(built, catalog=cat, path=cpath)
                    loaded = load_custom_comps(path=cpath, season=cat.season)
                    self.assertEqual(len(loaded), 1)
                    self.assertEqual(loaded[0]["id"], saved["id"])
                    # Patch custom comp loader so lookup/CompLibrary/overlay_model read our temp custom comp
                    with patch("tft_assistant.lookup.load_custom_comps", return_value=loaded), \
                         patch("tft_assistant.comp_library.load_custom_comps", return_value=loaded):
                        p_cust = build_overlay_payload(
                            {"stage": "2-2", "shop_units": [u_ids[0], u_ids[2], None, None, None]},
                            cat, target_comp=saved["id"],
                        )
                        self.assertEqual(p_cust["mode"], "locked")
                        self.assertEqual(p_cust["name"], "测试自建阵容")
                        self.assertEqual(p_cust["tempo_compact"], "3-2拉6慢D追三星")
                        self.assertIsNotNone(p_cust["detail"]["mini_board"])
                        styles = {s["slot"]: s["style"] for s in p_cust["shop_highlight_slots"]}
                        self.assertEqual(styles[0], "priority")
                        self.assertEqual(styles[1], "early")
                    self.assertTrue(delete_custom_comp(saved["id"], path=cpath))
                    self.assertEqual(load_custom_comps(path=cpath), [])

                # 14) Comp-aware dynamic augment recommendations (trait, AD/AP, pace, stage/owned balance & live re-rank)
                from tft_assistant.lookup import compare_augments as _cmp_augs
                ahri_cid = next((c["id"] for c in cat.pack["comps"] if "阿狸" in c["name"] and "编舞师" in c["name"]), None)
                if draven_cid and ahri_cid:
                    aug_trio = ["DA_19_ChoreographerCrown", "DA_19_IllBeatsCrown", "DA_SwordOverflow"]
                    r_draven = _cmp_augs(cat, aug_trio, "3-2", draven_cid, bridge_academy=True)
                    r_ahri = _cmp_augs(cat, aug_trio, "3-2", ahri_cid, bridge_academy=True)
                    self.assertEqual(r_draven["ranked"][0]["id"], "DA_19_IllBeatsCrown")
                    self.assertEqual(r_draven["ranked"][-1]["id"], "DA_19_ChoreographerCrown")
                    self.assertEqual(r_draven["ranked"][-1]["fit_tag"], "与阵不搭")
                    self.assertEqual(r_ahri["ranked"][0]["id"], "DA_19_ChoreographerCrown")
                    self.assertEqual(r_ahri["ranked"][0]["fit_tag"], "极配阵容")
                    self.assertEqual(r_ahri["ranked"][-1]["id"], "DA_19_IllBeatsCrown")
                    self.assertEqual(r_ahri["ranked"][-1]["fit_tag"], "与阵不搭")

                    # build_overlay_payload dynamically re-ranks the same augment_choices when target_comp switches
                    aug_scan = {"stage": "3-2", "augment_choices": aug_trio}
                    ov_d = build_overlay_payload(aug_scan, cat, target_comp=draven_cid)
                    ov_a = build_overlay_payload(aug_scan, cat, target_comp=ahri_cid)
                    self.assertEqual(ov_d["mode"], "augments")
                    self.assertEqual(ov_d["items"][0]["id"], "DA_19_IllBeatsCrown")
                    self.assertIn("已锁阵适配", ov_d["target_line"])
                    self.assertEqual(ov_a["items"][0]["id"], "DA_19_ChoreographerCrown")
                    self.assertNotEqual(ov_d["signature"], ov_a["signature"])

                    # Unlocked board scan must NOT infer #1 comp to judge/penalize augments
                    unlocked_scan = {
                        "stage": "3-2",
                        "augment_choices": aug_trio,
                        "traits": [{"id": "DA_Trickshot19", "name": "花式射手", "count": 4, "active": True}],
                        "recap_units": [{"id": "DA_Draven19", "name": "德莱文"}],
                    }
                    ov_unl = build_overlay_payload(unlocked_scan, cat, target_comp=None)
                    self.assertEqual(ov_unl["mode"], "augments")
                    self.assertIn("通用评级", ov_unl["target_line"])
                    self.assertNotIn("按当前首选适配", ov_unl["target_line"])
                    self.assertTrue(all((it.get("comp_delta") or 0.0) == 0.0 for it in ov_unl["items"]))
                    self.assertTrue(all(it.get("fit_tag") != "与阵不搭" for it in ov_unl["items"]))

                # 15) Overlay header instant refresh button triggers silent in-game board scan
                self.assertIsNotNone(win.overlay.refresh_btn)
                self.assertEqual(win.overlay.refresh_btn.text(), "↻ 刷新")
                win.overlay.set_refreshing(True)
                self.assertFalse(win.overlay.refresh_btn.isEnabled())
                self.assertEqual(win.overlay.refresh_btn.text(), "刷新中")
                win.overlay.set_refreshing(False)
                self.assertTrue(win.overlay.refresh_btn.isEnabled())
                self.assertEqual(win.overlay.refresh_btn.text(), "↻ 刷新")
                with patch.object(win, "scan_current_board") as mock_scan:
                    win.overlay.refresh_btn.click()
                    mock_scan.assert_called_once_with(trigger="overlay")
            finally:
                win.close()
                self.qapp.processEvents()

    # 16) Main-carry crafts, component bias and unlocked Stage 1 opener guidance
    def test_stage1_carry_craft_and_component_skew(self):
        from tft_assistant.board_directions import recommend_directions
        from tft_assistant.data import DataStore

        cat = DataStore().load()
        # The two builds have identical rosters, item demand and strength. Only the main carry changes.
        guinsoo = "DA_GuinsoosRageblade"
        ad = {"unit": "DA_Ashe19", "items": [guinsoo, "DA_InfinityEdge"]}
        ap = {"unit": "DA_Ziggs19", "items": ["DA_NashorsTooth", "DA_HextechGunblade"]}
        comps = [
            {"id": key, "name": key, "units": [ad["unit"], ap["unit"]], "traits": ["DA_Trickshot19"],
             "builds": builds}
            for key, builds in (("ad", [ad, ap]), ("ap", [ap, ad]))
        ]

        def rank(parts):
            scan = {"stage": "1-3", "recap_units": [{"id": "DA_Kennen19"}], "inventory_components": parts}
            return recommend_directions(scan, cat, source="custom")["by_id"]

        bow, rod = "DA_Component_RecurveBow", "DA_Component_NeedlesslyLargeRod"
        sword, tear = "DA_Component_BFSword", "DA_Component_TearOfTheGoddess"
        with patch("tft_assistant.comp_library.load_custom_comps", return_value=comps):
            craft = rank({bow: 1, rod: 1})
            self.assertEqual(craft["ad"]["carry_craftable"], [guinsoo])
            self.assertIn("可直合主C核心装 " + cat.name(guinsoo), craft["ad"]["reasons"])
            self.assertEqual(craft["ap"]["carry_craftable"], [])
            self.assertGreater(craft["ad"]["score"], craft["ap"]["score"])
            self.assertEqual(craft["ad"]["fit_pct"], round(100 * .30 * (.45 + 2 * .26) / 3.2))
            self.assertEqual(craft["ap"]["fit_pct"], round(100 * .30 * (.18 + 2 * .26) / 3.2))

            # Each carry needs only one sword, so the second sword receives the lower weight.
            physical = rank({sword: 2, bow: 1})
            base_pct = 100 * .30 * (2 * .26 + .18) / 3.2
            self.assertEqual(physical["ad"]["fit_pct"], round(base_pct))
            self.assertEqual(physical["ap"]["fit_pct"], round(base_pct * .78))
            magic = rank({rod: 2, tear: 1})
            self.assertLess(magic["ad"]["fit_pct"], magic["ap"]["fit_pct"])
            # Bow + Belt makes Nashor's Tooth, so the AD skew cannot penalize Ziggs.
            nashor = rank({sword: 1, bow: 1, "DA_Component_GiantsBelt": 1})
            self.assertEqual(nashor["ap"]["fit_pct"], round(100 * .30 * (.45 + 3 * .26) / 3.2))

        # Zero-card & reroll guard: components alone must not push a 0-card reroll comp into Top 3
        # or outrank a comp where the player actually has board units + active trait.
        zero_board = recommend_directions(
            {"stage": "1-3", "inventory_components": {bow: 1, rod: 1}},
            cat, source="metatft", goal="win", limit=3,
        )
        self.assertTrue(all("赌狗" not in (c.get("name") or "") for c in zero_board["candidates"]))
        from tft_assistant.comp_library import CompLibrary
        lib_mt = CompLibrary(cat, "metatft")
        for c in zero_board["candidates"]:
            self.assertNotIn(lib_mt._entries[c["id"]]["pace_badge"], ("5级赌狗", "6级赌狗", "7级赌狗"))

        with_board = recommend_directions(
            {
                "stage": "2-1",
                "inventory_components": {bow: 1, rod: 1},
                "recap_units": [{"id": "DA_Draven19"}, {"id": "DA_Gnar19"}],
                "traits": [{"id": "DA_Trickshot19", "name": "花式射手", "count": 2, "active": True}],
            },
            cat, source="metatft", goal="win", limit=3,
        )
        self.assertIn("德莱文", with_board["candidates"][0]["name"])

        # Equal board fit (e.g. empty board all at 0%) obeys the selected goal metric (win_rate desc for win, avg_placement asc for placement)
        empty_rec_win = recommend_directions({"stage": "1-1"}, cat, source="metatft", goal="win", limit=5)
        cands_w = [c for c in empty_rec_win["candidates"] if c["fit_pct"] == 0]
        self.assertGreaterEqual(len(cands_w), 3)
        wins = [c["win_rate"] for c in cands_w]
        self.assertEqual(wins, sorted(wins, reverse=True))

        empty_rec_bal = recommend_directions({"stage": "1-1"}, cat, source="metatft", goal="placement", limit=5)
        cands_0 = [c for c in empty_rec_bal["candidates"] if c["fit_pct"] == 0]
        self.assertGreaterEqual(len(cands_0), 3)
        avgs = [c["avg_placement"] for c in cands_0]
        self.assertEqual(avgs, sorted(avgs))

    def test_stage1_opener_payload_and_shop_priority(self):
        from tft_assistant.data import DataStore
        from tft_assistant.overlay_model import build_overlay_payload, build_stage1_opener_guide

        cat = DataStore().load()
        # Without Senna or Ekko, Kennen/Qiyana must NOT highlight as 真伤收菜 (Illaoi still highlights as 大触掉钱)
        scan_no_td = {
            "stage": "1-3",
            "inventory_components": {"DA_Component_RecurveBow": 1, "DA_Component_NeedlesslyLargeRod": 1},
            "shop_units": ["DA_Kennen19", "DA_Qiyana19", "DA_Illaoi19", "DA_Ashe19", None],
        }
        no_td = build_overlay_payload(scan_no_td, cat)
        no_td_slots = {s["id"]: s for s in no_td["shop_highlight_slots"]}
        self.assertNotIn("DA_Kennen19", no_td_slots)
        self.assertNotIn("DA_Qiyana19", no_td_slots)
        self.assertEqual(no_td_slots["DA_Illaoi19"]["tag"], "大触掉钱")

        # When Ekko is dealt/in shop, True Damage cashout highlights activate (including Ekko/Kennen/Qiyana)
        ekko_g = build_stage1_opener_guide(
            {"stage": "1-3", "recap_units": [{"id": "DA_Ekko19"}],
             "shop_units": ["DA_Kennen19", "DA_Qiyana19", None, None, None]},
            cat,
        )
        self.assertEqual({s["id"]: s["tag"] for s in ekko_g["shop_slots"]},
                         {"DA_Kennen19": "真伤收菜", "DA_Qiyana19": "真伤收菜"})

        # With Senna on board, Stage 1 declutter caps highlights to <=2 slots prioritizing the pair first
        scan = {
            "stage": "1-3",
            "recap_units": [{"id": "DA_Senna19"}],
            "inventory_components": {"DA_Component_RecurveBow": 1, "DA_Component_NeedlesslyLargeRod": 1},
            "shop_units": ["DA_Kennen19", "DA_Kennen19", "DA_Qiyana19", "DA_Illaoi19", "DA_Ashe19"],
        }
        opened = build_overlay_payload(scan, cat)
        self.assertEqual(opened["mode"], "comps")
        self.assertTrue(opened["stage1_compact"])
        self.assertIn("2-1", opened["opener_banner"])
        self.assertIn(cat.name("DA_GuinsoosRageblade"), opened["opener_banner"])
        self.assertIn(opened["items"][0]["name"], opened["opener_banner"])
        slots = {s["slot"]: s for s in opened["shop_highlight_slots"]}
        self.assertEqual(set(slots), {0, 1})
        for i in (0, 1):
            uid = scan["shop_units"][i]
            self.assertEqual((slots[i]["id"], slots[i]["name"]), (uid, cat.name(uid)))
            self.assertEqual((slots[i]["style"], slots[i]["tag"], slots[i]["priority"]), ("pair", "★ 对子", True))

        # Without a pair, Senna activates Qiyana 真伤收菜 alongside Illaoi 大触掉钱 (still capped at 2 slots)
        scan_econ = {
            "stage": "1-3",
            "recap_units": [{"id": "DA_Senna19"}],
            "inventory_components": {"DA_Component_RecurveBow": 1, "DA_Component_NeedlesslyLargeRod": 1},
            "shop_units": ["DA_Qiyana19", "DA_Illaoi19", "DA_Ashe19", None, None],
        }
        opened_econ = build_overlay_payload(scan_econ, cat)
        self.assertIn("真伤收菜", opened_econ["shop_line"])
        econ_slots = {s["id"]: s for s in opened_econ["shop_highlight_slots"]}
        self.assertEqual(econ_slots["DA_Qiyana19"]["tag"], "真伤收菜")
        self.assertEqual(econ_slots["DA_Illaoi19"]["tag"], "大触掉钱")

        later = build_overlay_payload({**scan, "stage": "2-1"}, cat)
        self.assertIsNone(later.get("opener_banner"))
        self.assertEqual(later["shop_highlight_slots"], [])
        self.assertIsNone(build_stage1_opener_guide({}, cat))

        # Stage 1 centered top-bar fallback & auto-new-match reset surviving lobby blank scans
        from tft_assistant.board_scanner import FastBoardScanner
        from PIL import Image
        class _FakeBatch:
            def __init__(self, txts, scores):
                self.txts = txts
                self.scores = scores
        class _FakeStage1OCR:
            def __call__(self, inp):
                # Emulate Stage 1 PvP HUD where main stage box only catches "1" while level reads "2级"
                n = len(inp.img)
                return _FakeBatch(["1", "2级", "0"] + [""] * max(0, n - 3), [0.992, 0.99, 0.9] + [0.0] * max(0, n - 3))
        scanner = FastBoardScanner(cat, ocr=_FakeStage1OCR())
        img = Image.new("RGB", (1920, 1080), (18, 20, 26))
        res_s1 = scanner._read_text(img)
        self.assertEqual(res_s1["stage"], "1-2")
        self.assertEqual(res_s1["level"], 2)

        # Auto-new-match must still fire after loading-screen blank scans wipe last_board_scan
        with patch("tft_assistant.qt_ui.app.QtApp.save_strategy"), \
             patch("tft_assistant.qt_ui.app.QtApp.update_overlay"):
            win = QtApp(start_hotkeys=False)
            try:
                win.set_target_comp(cat.pack["comps"][0]["id"])
                self.assertIsNotNone(win.state.target_comp)
                win._apply_board_scan({"stage": "6-3", "level": 7, "shop_units": [None]*5}, cat, False, "auto")
                # Simulate post-game lobby / loading screen empty scans
                win._apply_board_scan({"stage": None, "level": None, "shop_units": [None]*5}, cat, False, "auto")
                win._apply_board_scan({"stage": None, "level": None, "shop_units": [None]*5}, cat, False, "auto")
                # New match starts at Stage 1-2 -> must auto-unlock previous match target_comp!
                win._apply_board_scan(
                    {"stage": "1-2", "level": 2, "shop_units": ["DA_Kennen19", "DA_Kennen19", None, None, None]},
                    cat, False, "auto",
                )
                self.assertIsNone(win.state.target_comp)

                # 17) Granular shop highlight & helper toggle preferences (persistence + payload filtering + Settings UI)
                import tempfile
                from pathlib import Path
                from tft_assistant.overlay_model import load_overlay_prefs, save_overlay_prefs
                with tempfile.TemporaryDirectory() as tmpdir:
                    ppath = Path(tmpdir) / "overlay.json"
                    saved = save_overlay_prefs({"opener_econ": False, "shop_hl_early": False, "show_reforge_hint": False}, path=ppath)
                    reloaded = load_overlay_prefs(path=ppath)
                    self.assertFalse(reloaded["opener_econ"])
                    self.assertFalse(reloaded["shop_hl_early"])
                    self.assertFalse(reloaded["show_reforge_hint"])
                    self.assertTrue(reloaded["opener_pair"])

                # Disabling opener_econ hides Qiyana/Illaoi econ tags while keeping shop pairs (capped at <=2 slots)
                s1_no_econ = build_stage1_opener_guide(
                    {"stage": "1-3", "inventory_components": {"DA_Component_RecurveBow": 1, "DA_Component_NeedlesslyLargeRod": 1},
                     "shop_units": ["DA_Kennen19", "DA_Kennen19", "DA_Qiyana19", "DA_Illaoi19", "DA_Ashe19"]},
                    cat, prefs={"opener_econ": False},
                )
                self.assertEqual([s["style"] for s in s1_no_econ["shop_slots"]], ["pair", "pair"])
                # Disabling opener_enabled turns off Stage 1 opener guide completely
                self.assertIsNone(build_stage1_opener_guide({"stage": "1-3", "shop_units": ["DA_Kennen19"]*2}, cat, prefs={"opener_enabled": False}))
                # Disabling show_reforge_hint & show_seraphine_alert & show_pacing_hint suppresses them in overlay payload
                p_quiet = build_overlay_payload(
                    {"stage": "2-3", "has_reforger": True,
                     "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_ChainVest": 1}},
                    cat, target_comp="431005",
                    prefs={"show_seraphine_alert": False, "show_reforge_hint": False, "show_pacing_hint": False},
                )
                self.assertIsNone(p_quiet["seraphine_highlight"])
                self.assertIsNone(p_quiet["reforge_line"])
                self.assertIsNone(p_quiet["pacing_hint"])
                self.assertIsNone(p_quiet["tempo_compact"])

                # Settings dialog renders Tab 2 granular toggle controls and syncs parent/child toggles
                with patch("tft_assistant.qt_ui.app.save_overlay_prefs", side_effect=lambda p: p):
                    sdlg = QtSettingsDialog(win)
                    self.assertEqual(sdlg.tabs.count(), 2)
                    self.assertNotIn("视觉模型", " ".join(sdlg.tabs.tabText(i) for i in range(sdlg.tabs.count())))
                    self.assertIn("opener_econ", sdlg.pref_toggles)
                    sdlg.pref_toggles["opener_enabled"].setChecked(False)
                    self.assertFalse(sdlg.pref_toggles["opener_econ"].isEnabled())
                    sdlg.pref_toggles["opener_enabled"].setChecked(True)
                    self.assertTrue(sdlg.pref_toggles["opener_econ"].isEnabled())
                    sdlg.close()

                # 18) Stage 1 bench purchase diff tracking (★ 对子 / ★ 合二星) + 3s Stage 1 scan interval
                win._reset_match_progress()
                win._track_stage1_shop_purchases("1-2", ["DA_Elise19", "DA_Elise19", "DA_Lillia19", "DA_Olaf19", "DA_Taric19"])
                # Buy 1 Lillia while other 4 cards stay unchanged -> bench Lillia tracked
                win._track_stage1_shop_purchases("1-2", ["DA_Elise19", "DA_Elise19", None, "DA_Olaf19", "DA_Taric19"])
                # Buy 2 Elise while Olaf & Taric stay unchanged -> 2x Elise tracked
                win._track_stage1_shop_purchases("1-2", [None, None, None, "DA_Olaf19", "DA_Taric19"])
                self.assertEqual(win.stage1_bought_counts.get("DA_Lillia19"), 1)
                self.assertEqual(win.stage1_bought_counts.get("DA_Elise19"), 2)
                # Next round (1-3) refreshes shop -> Lillia highlights as ★ 对子, Elise highlights as ★ 合二星!
                g_bench = build_stage1_opener_guide(
                    {"stage": "1-3", "shop_units": ["DA_Lillia19", "DA_Elise19", "DA_Gnar19", "DA_Zoe19", "DA_Sett19"],
                     "stage1_owned_counts": dict(win.stage1_bought_counts)},
                    cat,
                )
                tags_by_uid = {s["id"]: s["tag"] for s in g_bench["shop_slots"]}
                self.assertEqual(tags_by_uid.get("DA_Lillia19"), "★ 对子")
                self.assertEqual(tags_by_uid.get("DA_Elise19"), "★ 合二星")
                # Stage 2-1 retains Stage 1 bought-card counts for 2-1 augment checks (e.g. Solo Leveling); Stage 2-2 clears it
                win._track_stage1_shop_purchases("2-1", ["DA_Gnar19", None, None, None, None])
                self.assertEqual(win.stage1_bought_counts.get("DA_Elise19"), 2)
                win._track_stage1_shop_purchases("2-2", ["DA_Gnar19", None, None, None, None])
                self.assertEqual(win.stage1_bought_counts, {})

                # Stage 1 auto_tick fires at 3.0s interval instead of 5.0s
                import time as _t
                win.auto_board_scan = True
                win.last_board_scan = {"stage": "1-2"}
                win.last_auto_board_attempt = _t.monotonic() - 3.2
                with patch.object(win, "scan_current_board") as mock_scan:
                    win.auto_tick()
                    mock_scan.assert_called_once_with(trigger="auto")
                win.last_board_scan = {"stage": "2-2"}
                win.last_auto_board_attempt = _t.monotonic() - 3.2
                with patch.object(win, "scan_current_board") as mock_scan2:
                    win.auto_tick()
                    mock_scan2.assert_not_called()

                # 19) Non-augment round OCR skip + idle lobby 12s backoff + Scout 2-frame anti-pollution
                from tft_assistant.board_scanner import _text_crops
                from tft_assistant.board_directions import detect_held_emblems
                from tft_assistant.qt_ui.app import _is_empty_lobby_frame, _is_suspected_scout_frame

                win._reset_match_progress()
                win.last_board_scan = {"stage": "2-5"}
                self.assertFalse(win._should_scan_augments("auto"))
                self.assertTrue(win._should_scan_augments("hotkey"))
                win.last_board_scan = {"stage": "3-2"}
                self.assertTrue(win._should_scan_augments("auto"))
                blank_rgb = Image.new("RGB", (640, 360), (255, 255, 255))
                crops_no_aug = _text_crops(blank_rgb, scan_augments=False)
                self.assertFalse(any(k.startswith("choice_") for k in crops_no_aug))

                # Idle lobby empty-frame backoff (3 consecutive empty scans -> 12s interval)
                empty_scan = {
                    "stage": None, "level": None, "gold": None, "shop_units": [None] * 5,
                    "traits": [], "equipped_items": [], "inventory_items": [],
                    "recap_units": [], "augment_choices": [],
                }
                self.assertTrue(_is_empty_lobby_frame(empty_scan))
                win._empty_scan_streak = 3
                win.last_board_scan = {"stage": "1-2"}
                win.last_auto_board_attempt = _t.monotonic() - 6.0
                with patch.object(win, "scan_current_board") as mock_idle:
                    win.auto_tick()
                    mock_idle.assert_not_called()
                win.last_auto_board_attempt = _t.monotonic() - 12.5
                with patch.object(win, "scan_current_board") as mock_idle2:
                    win.auto_tick()
                    mock_idle2.assert_called_once_with(trigger="auto")
                win._empty_scan_streak = 0

                # Scout frame anti-pollution guard: disjoint opponent traits on same stage ignored on 1st frame
                home_scan = {
                    "stage": "3-5", "level": 7, "gold": 40,
                    "traits": [{"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 3, "active": True},
                               {"id": "DA_Juggernaut19", "name": "主宰", "count": 2, "active": True}],
                    "equipped_items": ["DA_InfinityEdge", "DA_GuinsoosRageblade"],
                    "inventory_items": [], "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                }
                opp_scan = {
                    "stage": "3-5", "level": 7, "gold": 40,
                    "traits": [{"id": "DA_KDA19", "name": "K/DA", "count": 5, "active": True},
                               {"id": "DA_Arcanist19", "name": "法师", "count": 4, "active": True}],
                    "equipped_items": ["DA_JeweledGauntlet", "DA_SpearOfShojin"],
                    "inventory_items": [], "inventory_components": {}, "recap_units": [], "shop_units": [None] * 5,
                }
                self.assertTrue(_is_suspected_scout_frame(home_scan, opp_scan))
                win._reset_match_progress()
                win._apply_board_scan(home_scan, cat, False, "auto")
                win._apply_board_scan(opp_scan, cat, False, "auto")
                # 1st opponent scout frame must NOT pollute equipped_items or traits
                self.assertNotIn("DA_JeweledGauntlet", win.last_board_scan.get("equipped_items", []))
                self.assertEqual(
                    {t["id"] for t in win.last_board_scan.get("traits", [])},
                    {"DA_DemonVision19", "DA_Juggernaut19"},
                )

                # 20) Auto-capture clicked augment on modal close + 1-click switch + emblem boost + roster progress + manual item toggle + Stage 1 badge adjust
                all_augs = list(cat.entities["augments"].keys())[:3]
                win._reset_match_progress()
                aug_open_scan = {**home_scan, "stage": "2-1", "augment_choices": list(all_augs)}
                win._apply_board_scan(aug_open_scan, cat, False, "auto")
                self.assertIsNotNone(win._active_aug_session)
                win._active_aug_session["clicked_slot"] = 1
                win._active_aug_session["clicked_ts"] = _t.monotonic()
                win._active_aug_session["click_locked"] = True
                aug_closed_scan = {**home_scan, "stage": "2-1", "augment_choices": []}
                win._apply_board_scan(aug_closed_scan, cat, False, "auto")
                self.assertIn(all_augs[1], win.owned_augments)
                win.switch_auto_augment(all_augs[1], all_augs[2])
                self.assertIn(all_augs[2], win.owned_augments)
                self.assertNotIn(all_augs[1], win.owned_augments)

                # Held emblem detection & overlay emblem_line
                emb_scan = {**home_scan, "inventory_items": ["DA_DemonVision19_Emblem"]}
                embs = detect_held_emblems(emb_scan, cat)
                self.assertTrue(any(e["trait_id"] == "DA_DemonVision19" for e in embs))
                p_emb = build_overlay_payload(emb_scan, cat, source="metatft", goal="win")
                self.assertIn("摇滚恶魔纹章", p_emb.get("emblem_line") or "")

                # Locked-comp roster_progress_line + 1-click manual owned item override
                win._reset_match_progress()
                draven_id = "431015"
                win.set_target_comp(draven_id)
                lock_scan = {
                    "stage": "3-5", "level": 6, "gold": 40,
                    "traits": [{"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 3, "active": True}],
                    "equipped_items": [], "inventory_items": [], "inventory_components": {},
                    "recap_units": [{"id": "DA_Draven19", "name": "德莱文", "stars": 2, "stars_known": True}],
                    "shop_units": [None] * 5,
                }
                win.last_board_scan = dict(lock_scan)
                p_lock_before = win._build_board_overlay_payload()
                self.assertIn("成型", p_lock_before.get("roster_progress_line") or "")
                self.assertIn("缺：", p_lock_before.get("roster_progress_line") or "")
                first_core_id = p_lock_before["detail"]["gear"][0]["items"][0]["id"]
                self.assertFalse(p_lock_before["detail"]["gear"][0]["items"][0]["owned"])
                win.toggle_manual_item(first_core_id)
                p_lock_after = win._build_board_overlay_payload()
                self.assertTrue(p_lock_after["detail"]["gear"][0]["items"][0]["owned"])
                # Toggle again removes the manual owned mark cleanly
                win.toggle_manual_item(first_core_id)
                p_lock_reset = win._build_board_overlay_payload()
                self.assertFalse(p_lock_reset["detail"]["gear"][0]["items"][0]["owned"])

                # Stage 1 bench badge manual adjustment (+1 / -1)
                win._reset_match_progress()
                win.last_board_scan = {"stage": "1-2", "shop_units": ["DA_Lillia19", None, None, None, None], "recap_units": [], "inventory_components": {}}
                win.adjust_stage1_bought("DA_Lillia19", 2)
                self.assertEqual(win.stage1_bought_counts.get("DA_Lillia19"), 2)
                g_s1 = build_stage1_opener_guide(win.last_board_scan, cat)
                self.assertTrue(any(b["id"] == "DA_Lillia19" and b["count"] == 2 for b in g_s1.get("bought_badges") or ()))
                win.adjust_stage1_bought("DA_Lillia19", -2)
                self.assertNotIn("DA_Lillia19", win.stage1_bought_counts)

                # Recording / Demo mode live toggle updates Win32 display affinity flag cleanly
                from tft_assistant.qt_ui.theme import overlay_allow_capture
                with patch("tft_assistant.qt_ui.app.save_overlay_prefs", side_effect=lambda p: p):
                    win.set_recording_mode(True)
                    self.assertTrue(win.recording_mode)
                    self.assertTrue(overlay_allow_capture())
                    win.set_recording_mode(False)
                    self.assertFalse(win.recording_mode)
                    self.assertFalse(overlay_allow_capture())

                # 21) Already 2-star non-3-star core cards (and 3-star priority cards) stop highlighting in shop
                from tft_assistant.board_directions import BoardScanStabilizer
                from tft_assistant.comp_library import CompLibrary
                from tft_assistant.overlay_model import _shop_highlight_slots

                draven_det = CompLibrary(cat, "metatft").details("431015")
                draven_roster = [u["id"] for u in draven_det["units"] if u.get("id")]
                draven_3s = [u["id"] for u in (draven_det.get("three_star_targets") or []) if u.get("id")]
                prio_uid = draven_3s[0] if draven_3s else draven_roster[0]
                non3_uid = next(u for u in draven_roster if u not in set(draven_3s))
                # 1-star non-3-star core -> highlighted; 2-star prio -> highlighted
                s_need = _shop_highlight_slots(
                    {
                        "shop_units": [non3_uid, prio_uid, None, None, None],
                        "recap_units": [
                            {"id": non3_uid, "stars": 1, "stars_known": True},
                            {"id": prio_uid, "stars": 2, "stars_known": True},
                        ],
                    },
                    draven_roster, draven_3s, cat,
                )
                self.assertEqual([s["id"] for s in s_need], [non3_uid, prio_uid])
                # 2-star non-3-star core -> suppressed! 2-star prio -> STILL highlighted!
                stab = BoardScanStabilizer()
                f1 = stab.stabilize({
                    "stage": "3-5", "shop_units": [non3_uid, prio_uid, None, None, None],
                    "recap_units": [
                        {"id": non3_uid, "stars": 2, "stars_known": True},
                        {"id": prio_uid, "stars": 2, "stars_known": True},
                    ],
                })
                s_2star = _shop_highlight_slots(f1, draven_roster, draven_3s, cat)
                self.assertEqual([s["id"] for s in s_2star], [prio_uid])
                # Even if a later frame briefly loses star OCR on non3_uid, stabilizer keeps it latched at 2★
                f2 = stab.stabilize({
                    "stage": "3-5", "shop_units": [non3_uid, prio_uid, None, None, None],
                    "recap_units": [
                        {"id": non3_uid, "stars": None, "stars_known": False},
                        {"id": prio_uid, "stars": 3, "stars_known": True},
                    ],
                })
                # Now prio_uid is 3★ and non3_uid is latched 2★ -> BOTH stop highlighting!
                s_done = _shop_highlight_slots(f2, draven_roster, draven_3s, cat)
                self.assertEqual(s_done, [])

                # 22) Special pre-condition evaluator for "独自升级" (DA_SoloLeveling)
                from tft_assistant.lookup import compare_augments

                # Case A: 2-1 Briar + Bloodthirster craftable (BF Sword + Cloak) -> 天胡可拿 (+1.10)
                solo_good = compare_augments(
                    cat, ["DA_SoloLeveling", "DA_SoloPlate", ""], stage="2-1",
                    scan={
                        "stage": "2-1",
                        "recap_units": [{"id": "DA_Briar19", "stars": 1, "stars_known": True}],
                        "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_NegatronCloak": 1},
                        "equipped_items": [], "inventory_items": [], "shop_units": [],
                    },
                )
                row_good = next(r for r in solo_good["choices"] if r.get("id") == "DA_SoloLeveling")
                self.assertEqual(row_good["fit_tag"], "天胡可拿")
                self.assertEqual(row_good["fit_tone"], "gold")
                self.assertGreaterEqual(row_good["comp_delta"], 1.0)
                self.assertTrue(any("贝蕾亚" in txt for txt in row_good["reasons"]))
                self.assertTrue(any("饮血剑" in txt for txt in row_good["reasons"]))

                # Case B: 2-1 2★ Olaf (via Stage 1 bench 3 copies) + Warmog (2x Belt) -> 天胡可拿
                solo_olaf = compare_augments(
                    cat, ["DA_SoloLeveling", "DA_SoloPlate", ""], stage="2-1",
                    scan={
                        "stage": "2-1",
                        "recap_units": [],
                        "stage1_owned_counts": {"DA_Olaf19": 3},
                        "inventory_components": {"DA_Component_GiantsBelt": 2},
                        "equipped_items": [], "inventory_items": [], "shop_units": [],
                    },
                )
                row_olaf = next(r for r in solo_olaf["choices"] if r.get("id") == "DA_SoloLeveling")
                self.assertEqual(row_olaf["fit_tag"], "天胡可拿")
                self.assertTrue(any("奥拉夫" in txt for txt in row_olaf["reasons"]))

                # Case C: 2-1 weak 1-star ranged unit + pure AP/crit components -> 慎拿·条件不足
                solo_bad = compare_augments(
                    cat, ["DA_SoloLeveling", "DA_SoloPlate", ""], stage="2-1",
                    scan={
                        "stage": "2-1",
                        "recap_units": [{"id": "DA_Varus19", "stars": 1, "stars_known": True}],
                        "inventory_components": {"DA_Component_NeedlesslyLargeRod": 1, "DA_Component_SparringGloves": 1},
                        "equipped_items": [], "inventory_items": [], "shop_units": ["DA_Zoe19", None, None, None, None],
                    },
                )
                row_bad = next(r for r in solo_bad["choices"] if r.get("id") == "DA_SoloLeveling")
                self.assertEqual(row_bad["fit_tag"], "慎拿·条件不足")
                self.assertEqual(row_bad["fit_tone"], "warn")
                self.assertLessEqual(row_bad["comp_delta"], -0.8)

                # Jeweled Lotus overlap warning when player already owns IE or JG
                jl_overlap = compare_augments(
                    cat, ["DA_JeweledLotus_I", "DA_JeweledLotus_II", ""], stage="3-2",
                    scan={"stage": "3-2", "equipped_items": ["DA_JeweledGauntlet"], "inventory_items": []},
                )
                jl1 = next(r for r in jl_overlap["choices"] if r.get("id") == "DA_JeweledLotus_I")
                jl2 = next(r for r in jl_overlap["choices"] if r.get("id") == "DA_JeweledLotus_II")
                self.assertEqual(jl1["fit_tag"], "收益稀释")
                self.assertEqual(jl1["fit_tone"], "warn")
                self.assertLessEqual(jl1["comp_delta"], -0.9)
                self.assertEqual(jl2["fit_tag"], "收益稀释")
                self.assertLessEqual(jl2["comp_delta"], -0.65)
                jl_clean = compare_augments(
                    cat, ["DA_JeweledLotus_I", "DA_SoloPlate", ""], stage="2-1",
                    scan={"stage": "2-1", "equipped_items": [], "inventory_items": []},
                )
                jl1_clean = next(r for r in jl_clean["choices"] if r.get("id") == "DA_JeweledLotus_I")
                self.assertEqual(jl1_clean["comp_delta"], 0.0)
                self.assertNotEqual(jl1_clean["fit_tag"], "收益稀释")

                # 23) Version comparison, silent release update badge, Welcome Guide & Diagnostics feedback dialog
                from tft_assistant import APP_VERSION, is_newer_version, parse_version_tuple
                from tft_assistant.qt_ui.dialogs import QtWelcomeGuideDialog

                self.assertEqual(parse_version_tuple("v1.2.3"), (1, 2, 3))
                self.assertTrue(is_newer_version("v1.2.0", "1.1.0"))
                self.assertFalse(is_newer_version("v1.1.0", "1.1.0"))
                self.assertFalse(is_newer_version("v1.0.9", "1.1.0"))
                self.assertTrue(APP_VERSION.startswith("1."))

                self.assertTrue(win.update_badge_btn.isHidden())
                win.release_check_results.put({"tag": "v1.9.0", "url": "https://github.com/Nekodake/TFT_Decision_Engine/releases/latest"})
                win.drain_release_check()
                self.assertFalse(win.update_badge_btn.isHidden())
                self.assertIn("v1.9.0", win.update_badge_btn.text())

                wdlg = QtWelcomeGuideDialog(win)
                self.qapp.processEvents()
                wdlg.close()
                ddlg = QtDiagnosticsDialog(win)
                self.qapp.processEvents()
                ddlg.close()

                # 24) Regression tests for live Emblem-lobby bugs:
                #  (a) Stage 1 flicker rollback & single-count per shop slot (no x4/x3 inflation!)
                win._reset_match_progress()
                win._track_stage1_shop_purchases("1-3", ["DA_Ziggs19", "DA_Katarina19", "DA_Olaf19", "DA_Taric19", "DA_Neeko19"])
                # Flicker Katarina -> None -> Katarina -> None multiple times within same shop roll
                win._track_stage1_shop_purchases("1-3", ["DA_Ziggs19", None, "DA_Olaf19", "DA_Taric19", "DA_Neeko19"])
                self.assertEqual(win.stage1_bought_counts.get("DA_Katarina19"), 1)
                win._track_stage1_shop_purchases("1-3", ["DA_Ziggs19", "DA_Katarina19", "DA_Olaf19", "DA_Taric19", "DA_Neeko19"])
                self.assertNotIn("DA_Katarina19", win.stage1_bought_counts)  # Rolled back flicker!
                win._track_stage1_shop_purchases("1-3", ["DA_Ziggs19", None, "DA_Olaf19", "DA_Taric19", "DA_Neeko19"])
                self.assertEqual(win.stage1_bought_counts.get("DA_Katarina19"), 1)

                #  (b) Holding True Damage Emblem triggers 真伤收菜 in Stage 1 + 3 emblems all shown stably
                td_emb_g = build_stage1_opener_guide(
                    {"stage": "1-2", "inventory_items": ["DA_TrueDamage19_Emblem"],
                     "shop_units": ["DA_Kennen19", "DA_Qiyana19", None, None, None]},
                    cat,
                )
                self.assertEqual({s["id"]: s["tag"] for s in td_emb_g["shop_slots"]},
                                 {"DA_Kennen19": "真伤收菜", "DA_Qiyana19": "真伤收菜"})
                p_3emb = build_overlay_payload(
                    {"stage": "2-2", "inventory_items": ["DA_TrueDamage19_Emblem", "DA_DemonVision19_Emblem", "DA_Juggernaut19_Emblem"]},
                    cat,
                )
                for nm in ("真实伤害纹章", "摇滚恶魔纹章", "主宰纹章"):
                    self.assertIn(nm, p_3emb.get("emblem_line") or "")

                #  (c) Confirmed card click auto-captures; hover-only or click on unresolved slot NEVER mis-records another slot
                import time as _time
                win._reset_match_progress()
                win._apply_board_scan({**home_scan, "stage": "2-1", "augment_choices": [all_augs[0], all_augs[1], ""]}, cat, False, "auto")
                # Simulate hovering slot 1 then clicking unresolved slot 2 -> must NOT falsely record slot 1!
                win._active_aug_session["last_hover_slot"] = 1
                win._active_aug_session["last_hover_ts"] = _time.monotonic()
                win._active_aug_session["clicked_slot"] = 2
                win._active_aug_session["clicked_ts"] = _time.monotonic()
                win._active_aug_session["click_locked"] = True
                win._apply_board_scan({**home_scan, "stage": "2-1", "augment_choices": []}, cat, False, "auto")
                self.assertEqual(win.owned_augments, [])
                self.assertIsNotNone(win._pending_aug_pick)
                p_pend = win._build_board_overlay_payload()
                self.assertEqual(len(p_pend.get("pending_aug_pick") or []), 2)
                win.record_owned_augment(all_augs[0])
                self.assertIsNone(win._pending_aug_pick)

                # Confirmed click on resolved slot 0 auto-captures cleanly
                win._reset_match_progress()
                win._apply_board_scan({**home_scan, "stage": "2-1", "augment_choices": list(all_augs)}, cat, False, "auto")
                win._active_aug_session["clicked_slot"] = 0
                win._active_aug_session["clicked_ts"] = _time.monotonic()
                win._active_aug_session["click_locked"] = True
                win._apply_board_scan({**home_scan, "stage": "2-1", "augment_choices": []}, cat, False, "auto")
                self.assertEqual(win.owned_augments, [all_augs[0]])
                self.assertIsNone(win._pending_aug_pick)

                #  (d) DetailPopup prefers opening to the RIGHT (never covering center board) and flips left only near right edge
                from tft_assistant.qt_ui.overlay import DETAIL_POPUP_WIDTH, OVERLAY_RICH_WIDTH
                sr = win.overlay.screen().availableGeometry()
                right_room_x = max(sr.left() + 20, sr.right() - OVERLAY_RICH_WIDTH - DETAIL_POPUP_WIDTH - 24)
                win.overlay.move(right_room_x, 80)
                win.overlay.detail_popup.show_for(None, win.overlay, p_3emb["default_detail"], cat, pinned=True)
                self.qapp.processEvents()
                self.assertGreater(win.overlay.detail_popup.x(), win.overlay.x())
                # When dragged flush to the right screen edge, automatically flip to left so it never clips off-screen
                win.overlay.move(sr.right() - win.overlay.width() - 8, 80)
                win.overlay.detail_popup.show_for(None, win.overlay, p_3emb["default_detail"], cat, pinned=True)
                self.qapp.processEvents()
                self.assertLess(win.overlay.detail_popup.x(), win.overlay.x())
                win.overlay.detail_popup.hide_popup()
            finally:
                win.close()
                self.qapp.processEvents()

        # A recipe can point to an item holder even if the active comp pool has no flexible slams.
        for item, holder, components in [
            ("DA_GuinsoosRageblade", "DA_Ashe19", scan["inventory_components"]),
            ("DA_SpearOfShojin", "DA_Ziggs19", {"DA_Component_BFSword": 1, "DA_Component_TearOfTheGoddess": 1}),
        ]:
            with self.subTest(item=item):
                guide = build_stage1_opener_guide({
                    "stage": "1-4", "inventory_components": components,
                    "shop_units": ["DA_Ashe19", "DA_Ziggs19"],
                }, cat, slams=[])
                self.assertIn(cat.name(item), guide["banner_line"])
                self.assertEqual([s["id"] for s in guide["shop_slots"]], [holder])

        # Moving a highlight changes the signature even when the shop text stays the same.
        left = build_overlay_payload({**scan, "shop_units": ["DA_Kennen19", None]}, cat)
        right = build_overlay_payload({**scan, "shop_units": [None, "DA_Kennen19"]}, cat)
        self.assertEqual(left["shop_line"], right["shop_line"])
        self.assertNotEqual(left["signature"], right["signature"])

        guide = build_stage1_opener_guide({
            "stage": "1-2", "recap_units": [{"id": "DA_Qiyana19"}],
            "shop_units": ["DA_Qiyana19", "DA_Annie19", "DA_Taric19", "DA_Draven19", "DA_Draven19"],
            "inventory_components": {"DA_Component_NeedlesslyLargeRod": 1, "DA_Component_TearOfTheGoddess": 1},
        }, cat)
        self.assertEqual({s["slot"]: s["tag"] for s in guide["shop_slots"]}, {0: "★ 对子", 1: "带法装打工"})
        for parts, tag in [({}, "优质前排"), ({"DA_Component_ChainVest": 2}, "带肉装前排")]:
            front = build_stage1_opener_guide({
                "stage": "1-1", "inventory_components": parts, "shop_units": ["DA_Taric19"],
            }, cat)
            self.assertEqual(front["shop_slots"][0]["tag"], tag)

    def test_bridged_positioning_matches_comp_roster(self):
        """Every MetaTFT comp with a bridged 4x7 board must match its exact roster 1-to-1 with unique hexes."""
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.data import DataStore
        from tft_assistant.overlay_model import resolve_positioning

        cat = DataStore().load()
        lib = CompLibrary(cat, "metatft")
        checked = 0
        for cid in lib.comps:
            details = lib.details(cid)
            pos = resolve_positioning(details, cat)
            if not pos:
                continue
            checked += 1
            roster_ids = [u["id"] for u in (details.get("units") or []) if u.get("id") in cat.entities["champions"]]
            champ_cells = [cell for cell in pos["cells"] if not cell.get("is_special")]
            board_ids = [cell["id"] for cell in champ_cells]
            board_indices = [cell["board_index"] for cell in pos["cells"]]
            self.assertEqual(
                set(board_ids), set(roster_ids),
                f"{cid} {details['name']} board units differ from roster",
            )
            self.assertEqual(len(board_ids), len(set(board_ids)), f"{cid} has duplicate champions on board")
            self.assertEqual(len(board_indices), len(set(board_indices)), f"{cid} has overlapping hex indices")
            self.assertTrue(all(0 <= idx < 28 for idx in board_indices))

        self.assertGreaterEqual(checked, 20)
        # Specific user-reported case: 非主流 · 奇亚娜 must include 奎桑提 on frontline and drop non-roster Academy extras
        if "431010" in lib.comps:
            q_det = lib.details("431010")
            q_pos = resolve_positioning(q_det, cat)
            self.assertIsNotNone(q_pos)
            by_id = {c["id"]: c for c in q_pos["cells"]}
            self.assertIn("DA_KSante19", by_id)
            self.assertIn(by_id["DA_KSante19"]["row"], (0, 1))
            self.assertNotIn("DA_Leona19", by_id)
            self.assertNotIn("DA_Aurora19", by_id)

    def test_custom_comp_in_recommendation_pool(self):
        """Player-created custom comps appear in QtCompPoolDialog ('我的自建') and compete in live recommendations."""
        import tempfile
        from pathlib import Path
        from tft_assistant import custom_comps as cc_mod
        from tft_assistant.board_directions import recommend_directions
        from tft_assistant.data import DataStore
        from tft_assistant.overlay_model import active_pool_ids, build_overlay_payload
        from tft_assistant.qt_ui.dialogs import QtCompPoolDialog

        cat = DataStore().load()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / "custom_comps.json"
            with patch.object(cc_mod, "CUSTOM_COMPS_PATH", tmp_path):
                saved = cc_mod.upsert_custom_comp({
                    "name": "自建泽丽蒙多",
                    "season": cat.season,
                    "pace": "灵活运营",
                    "position_units": [
                        {"id": "DA_Zeri19", "board_index": 27, "stars": 2, "items": ["DA_GuinsoosRageblade", "DA_InfinityEdge"]},
                        {"id": "DA_DrMundo19", "board_index": 3, "stars": 2, "items": ["DA_GargoyleStoneplate"]},
                        {"id": "DA_KSante19", "board_index": 4, "stars": 2, "items": []},
                    ],
                }, catalog=cat)
                cid = saved["id"]
                pool = {"enabled": True, "season": cat.season, "metatft": ["431010"], "academy": [], "custom": [cid]}

                # 1. Dialog lists the custom comp under "我的自建"
                dlg = QtCompPoolDialog(cat, pool, initial_source="custom")
                try:
                    self.assertIn("custom", dlg.libraries)
                    self.assertEqual(dlg.current_source, "custom")
                    self.assertIn(cid, dlg._row_widgets)
                    self.assertEqual(dlg.result_pool()["custom"], [cid])
                finally:
                    dlg.close()

                # 2. active_pool_ids merges MetaTFT + selected custom comps
                merged = active_pool_ids(pool, "metatft", cat)
                self.assertIn(cid, merged)

                # 3. Live board recommendation & overlay payload rank and render the custom comp cleanly
                scan = {
                    "stage": "4-2",
                    "recap_units": [{"id": "DA_Zeri19"}, {"id": "DA_DrMundo19"}, {"id": "DA_KSante19"}],
                    "equipped_items": ["DA_GuinsoosRageblade", "DA_InfinityEdge"],
                    "inventory_components": {"DA_Component_ChainVest": 1, "DA_Component_NegatronCloak": 1},
                }
                rec = recommend_directions(scan, cat, source="metatft", allowed_comps=merged)
                self.assertTrue(rec["candidates"])
                self.assertEqual(rec["candidates"][0]["id"], cid)

                payload = build_overlay_payload(scan, cat, source="metatft", allowed_comps=merged)
                self.assertEqual(payload["items"][0]["id"], cid)
                self.assertEqual(payload["items"][0]["name"], "自建泽丽蒙多")
                self.assertIsNotNone(payload["items"][0]["detail"]["mini_board"])

    def test_full_game_video_bugfixes(self):
        """Regression tests for Spatula/Pan crafting, late-game emblem suppression, augment tier OCR & Lv9 pacing."""
        from tft_assistant.board_scanner import _resolve_augment_ocr_detailed
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.data import DataStore
        from tft_assistant.lookup import compare_augments
        from tft_assistant.overlay_model import (
            build_overlay_payload, build_spatula_pan_advice, craftable_and_carousel, pacing_advice,
        )

        cat = DataStore().load()
        lib = CompLibrary(cat, "metatft")
        morde_id = "431001"
        self.assertIn(morde_id, lib.comps)
        morde_det = lib.details(morde_id)

        # 1) Frying Pan + Cloak in Pentakill Morde -> suggests Mosher emblem & protects Cloak from Reforger!
        pan_scan = {
            "stage": "5-1", "level": 9, "gold": 12, "has_reforger": True,
            "inventory_components": {
                "DA_Component_FryingPan": 1,
                "DA_Component_NegatronCloak": 1,
                "DA_Component_BFSword": 1,
            },
            "equipped_items": ["DA_EdgeOfNight", "DA_Bloodthirster", "DA_SteraksGage"],
        }
        line, protected = build_spatula_pan_advice(pan_scan, cat, details=morde_det)
        self.assertIsNotNone(line)
        self.assertIn("舞者纹章", line)
        self.assertIn("DA_Component_NegatronCloak", protected)
        hints = craftable_and_carousel(pan_scan, morde_det, cat)
        self.assertNotIn("DA_Component_NegatronCloak", [c["id"] for c in hints["reforge_candidates"]])
        # Stage 5-1+ carousel never suggests unrelated Swiftstriker emblem for Pentakill Morde
        self.assertNotIn("DA_Swiftstriker19_Emblem", [c["id"] for c in hints["carousel_components"]])

        # Unlocked mode with Frying Pan + Sword + Bow lists craftable emblems right now
        unlk_line, _ = build_spatula_pan_advice({
            "inventory_components": {
                "DA_Component_FryingPan": 1, "DA_Component_BFSword": 1, "DA_Component_RecurveBow": 1,
            }
        }, cat, details=None)
        self.assertIn("锅/铲可合", unlk_line)
        self.assertIn("音乐制作人纹章", unlk_line)
        self.assertIn("迅击鼓手纹章", unlk_line)

        # 2) Locked Stage 6-1 (or unrelated emblem) suppresses "已持转职 → 对应变阵" spam
        late_scan = {
            "stage": "6-1", "level": 9, "gold": 8,
            "recap_units": [{"id": u["id"]} for u in morde_det["units"]],
            "equipped_items": ["DA_Hitmaker19_Emblem"],
        }
        p_late = build_overlay_payload(late_scan, cat, source="metatft", target_comp=morde_id)
        self.assertIsNone(p_late["emblem_line"])

        # Locked early Stage 3-2 with matching Pentakill emblem gives in-comp placement hint (not "变阵")
        early_match_scan = {
            "stage": "3-2", "level": 6, "gold": 35,
            "recap_units": [{"id": "DA_Olaf19"}, {"id": "DA_Karthus19"}],
            "equipped_items": ["DA_Pentakill19_Emblem"],
        }
        p_early_match = build_overlay_payload(early_match_scan, cat, source="metatft", target_comp=morde_id)
        self.assertIn("转职优化", p_early_match["emblem_line"] or "")
        self.assertNotIn("变阵", p_early_match["emblem_line"] or "")

        # 3) Augment OCR tier & exclamation mark disambiguation + hybrid stat neutrality
        aid_cb3, q_cb3 = _resolve_augment_ocr_detailed("1星界赐福Ⅲ", 0.82, cat)
        self.assertEqual(aid_cb3, "DA_CelestialBlessingIII")
        self.assertEqual(q_cb3, 3)
        aid_tos2, q_tos2 = _resolve_augment_ocr_detailed("成吨的属性！", 0.87, cat)
        self.assertEqual(aid_tos2, "DA_TonsOfStatsII")
        self.assertEqual(q_tos2, 3)
        cmp_res = compare_augments(cat, ["DA_CommerceCore", "DA_TonsOfStatsII", "DA_HoldTheLine"], stage="4-2", target=morde_id)
        tos_row = next(r for r in cmp_res["choices"] if r["id"] == "DA_TonsOfStatsII")
        self.assertNotEqual(tos_row.get("fit_tone"), "warn")
        self.assertNotIn("偏法系", tos_row.get("fit_summary") or "")

        # 4) Level 9 / Stage 6-1 pacing never tells player to "再考虑上 9"
        p9 = pacing_advice("6-1", 9, 8, pace_badge="速9")
        self.assertIn("9级大成期", p9)
        self.assertNotIn("再考虑上 9", p9)


if __name__ == "__main__":
    unittest.main()
