"""Regression tests for the 7 match-audit fixes (augment capture, 4-2 burst econ, Classical link,
Verticality III OCR/tier reconciliation, Stage 5 false auto_new_match, scanner guards, and restart persistence)."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from tft_assistant.augment_pillar import AugmentPillarRecognizer, classify_pillar_icon_tier
from tft_assistant.board_scanner import (
    FastBoardScanner,
    _extract_title_line,
    _reconcile_augment_round_tiers,
    _resolve_augment_ocr_detailed,
)
from tft_assistant.data import DataStore
from tft_assistant.lookup import _analyze_augment, compare_augments
from tft_assistant.overlay_model import build_overlay_payload, build_stage1_opener_guide
from tft_assistant.qt_ui.app import QtApp, is_new_match_transition


class MatchAuditRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = DataStore().load()
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(cls.catalog)
        cls._daily_patch = patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False)
        cls._daily_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._daily_patch.stop()

    def test_4_2_money_monsoon_beats_radiant_rascal_when_zero_econ_fast8_9(self):
        # 0 econ augments owned, locked Classical Thresh (fast8/9), Lv7 at 4-2 -> 摇钱树 should beat 光明无赖
        cmp_zero = compare_augments(
            self.catalog,
            ["DA_MoneyMonsoon", "DA_VerticalityIII", "DA_RadiantRascal"],
            "4-2",
            "431004",
            bridge_academy=True,
            scan={"stage": "4-2", "level": 7, "gold": 15},
            owned_augments=["DA_Classical19_CombatAugment", "DA_BigGrabBag"],
        )
        self.assertEqual(cmp_zero["best"]["id"], "DA_MoneyMonsoon")
        mm = next(c for c in cmp_zero["choices"] if c["id"] == "DA_MoneyMonsoon")
        self.assertGreater(mm["comp_delta"], 0.0)
        self.assertIn("启动金", mm.get("fit_summary") or "")

        # When player ALREADY owns a pure econ augment, 摇钱树 must still be penalized at 4-2
        cmp_has_econ = compare_augments(
            self.catalog,
            ["DA_MoneyMonsoon", "DA_RadiantRascal"],
            "4-2",
            "431004",
            bridge_academy=True,
            scan={"stage": "4-2", "level": 8, "gold": 30},
            owned_augments=["DA_HedgeFund"],
        )
        self.assertEqual(cmp_has_econ["best"]["id"], "DA_RadiantRascal")
        mm2 = next(c for c in cmp_has_econ["choices"] if c["id"] == "DA_MoneyMonsoon")
        self.assertLess(mm2["comp_delta"], 0.0)

    def test_2_1_classical_combat_augment_recognized_as_classical_exclusive(self):
        feat = _analyze_augment(self.catalog, "DA_Classical19_CombatAugment")
        self.assertIn("古典乐", feat["linked_traits"])
        self.assertTrue(feat["is_trait_specific"])

        # Locked Classical Thresh -> 在剧院中永生 beats generic 反响
        cmp_cls = compare_augments(
            self.catalog,
            ["DA_Classical19_CombatAugment", "DA_Replication", "DA_BirthdayReunion"],
            "2-1",
            "431004",
            bridge_academy=True,
        )
        self.assertEqual(cmp_cls["best"]["id"], "DA_Classical19_CombatAugment")

        # Locked Pentakill Mordekaiser (431001) -> 在剧院中永生 is penalized as off-trait
        cmp_other = compare_augments(
            self.catalog,
            ["DA_Classical19_CombatAugment", "DA_Replication"],
            "2-1",
            "431001",
            bridge_academy=True,
        )
        self.assertEqual(cmp_other["best"]["id"], "DA_Replication")
        cls_choice = next(c for c in cmp_other["choices"] if c["id"] == "DA_Classical19_CombatAugment")
        self.assertLess(cls_choice["comp_delta"], 0.0)

    def test_reconcile_augment_round_tiers_and_border_free_title_trim(self):
        raw_choices = {
            1: {"slot": 1, "id": "DA_InvestedPlusPlus", "name": "投资++", "confidence": 0.98},
            2: {"slot": 2, "id": "DA_VerticalityI", "name": "纵深", "confidence": 0.99},
            3: {"slot": 3, "id": "DA_RadiantRascal", "name": "光明无赖", "confidence": 0.99},
        }
        _reconcile_augment_round_tiers(raw_choices, self.catalog)
        self.assertEqual(raw_choices[2]["id"], "DA_VerticalityIII")
        self.assertEqual(raw_choices[2]["name"], "纵深 III")

        # Synthetic card patch with bright left/right borders + centered white title band
        patch_bgr = np.zeros((80, 400, 3), dtype=np.uint8)
        patch_bgr[:, :8] = 240  # left card border
        patch_bgr[:, -8:] = 240  # right card border
        patch_bgr[20:42, 140:260] = 250  # centered title text
        trimmed = _extract_title_line(patch_bgr)
        # Borders must be excluded so width is tight around the 120px title (< 200px, not 400px)
        self.assertLess(trimmed.shape[1], 200)
        self.assertGreaterEqual(trimmed.shape[1], 100)

    def test_scanner_recognize_handles_empty_and_degenerate_crops(self):
        class _DummyOCR:
            def __call__(self, inp):
                class _R:
                    txts = ["ok"] * len(inp.img)
                    scores = [0.99] * len(inp.img)
                return _R()

        sc = FastBoardScanner(self.catalog, ocr=_DummyOCR(), icons=object(), recap=object())
        empty_res = sc._recognize([])
        self.assertEqual(list(empty_res.txts), [])
        bad_res = sc._recognize([np.zeros((0, 0, 3), np.uint8), np.zeros((2, 2, 3), np.uint8)])
        self.assertEqual(len(bad_res.txts), 2)
        self.assertEqual(len(bad_res.scores), 2)

    def test_stage5_carousel_noise_does_not_trigger_auto_new_match(self):
        prev_late = {"stage": "5-6", "level": 9, "gold": 4}
        # Mid/late frame with equipped item or active traits -> rejected immediately
        noisy_with_items = {
            "stage": None, "level": 1, "gold": None,
            "equipped_items": ["DA_GuinsoosRageblade"], "traits": [],
        }
        self.assertFalse(is_new_match_transition(prev_late, noisy_with_items))
        # Real explicit Stage 1-1 -> immediately True
        real_s1 = {"stage": "1-1", "level": 1, "gold": 0, "equipped_items": [], "traits": []}
        self.assertTrue(is_new_match_transition(prev_late, real_s1))

    def test_qt_app_single_frame_debounce_hover_capture_and_restart_persistence(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "active_match_state.json"
            win = QtApp(start_hotkeys=False)
            try:
                win._active_match_state_path = lambda: state_file
                win._strategy_config_path = lambda: Path(tmpdir) / "config" / "strategy.json"
                # 1. Single stage=None level=1 frame at Stage 5-6 must NOT wipe locked comp!
                win.state.target_comp = "431004"
                win._match_peak_stage = (5, 6)
                win._match_peak_level = 9
                win.last_board_scan = {"stage": "5-6", "level": 9, "gold": 4}
                win._apply_board_scan(
                    {"stage": None, "level": 1, "gold": None, "traits": [], "equipped_items": [],
                     "inventory_items": [], "shop_units": [None] * 5, "recap_units": [], "elapsed_ms": 10},
                    self.catalog, restore=False, trigger="auto",
                )
                self.assertEqual(win.state.target_comp, "431004")
                self.assertEqual(win._pending_new_match_streak, 1)

                # 2. Hover-at-close anti-cheat fallback auto-captures owned augment & persists to disk
                now = time.monotonic()
                win._active_aug_session = {
                    "choices": ["DA_MoneyMonsoon", "DA_VerticalityIII", "DA_RadiantRascal"],
                    "stage": "4-2",
                    "last_hover_slot": 0, "last_hover_ts": now - 0.3,
                    "hover_slot": 0, "hover_started_ts": now - 0.8,
                    "last_stable_slot": 0, "last_stable_ts": now - 0.3,
                    "clicked_slot": None, "clicked_ts": 0.0, "click_locked": False,
                    "last_reroll_click_ts": 0.0,
                }
                win._apply_board_scan(
                    {"stage": "4-2", "level": 8, "gold": 25, "traits": [], "equipped_items": [],
                     "inventory_items": [], "shop_units": [None] * 5, "recap_units": [], "elapsed_ms": 10},
                    self.catalog, restore=False, trigger="auto",
                )
                self.assertIn("DA_MoneyMonsoon", win.owned_augments)
                self.assertIsNone(win._pending_aug_pick)
                self.assertTrue(state_file.is_file())

                # 3. Verify persistence restore logic reads back owned augments
                win.owned_augments = []
                win.state.augments = []
                with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}):
                    win._restore_active_match_state()
                self.assertEqual(win.owned_augments, ["DA_MoneyMonsoon"])

                # 4. Resetting match clears persisted state file
                win._reset_match_progress(reason="user_new_match")
                self.assertEqual(win.owned_augments, [])
                self.assertFalse(state_file.exists())

                # 4b. Stage 1 hard invariant automatically clears stale restored augments from a prior match
                win.owned_augments = ["DA_18_FOURcing"]
                win.unlocked_champions = {"DA_Taliyah19"}
                win._match_peak_stage = None
                win._apply_board_scan(
                    {"stage": "1-2", "level": 2, "gold": 0, "traits": [], "equipped_items": [],
                     "inventory_items": [], "shop_units": [None] * 5, "recap_units": [], "elapsed_ms": 10},
                    self.catalog, restore=False, trigger="auto",
                )
                self.assertEqual(win.owned_augments, [])
                self.assertEqual(win.unlocked_champions, set())

                # 5. Verify custom sorting goal switcher (win / top4 / placement) syncs & validates cleanly
                from tft_assistant.board_directions import recommend_directions
                from tft_assistant.qt_ui.dialogs import QtSettingsDialog

                empty_scan = {"stage": "1-3", "level": 3, "gold": 5, "traits": [], "equipped_items": [],
                              "inventory_items": [], "shop_units": [None] * 5, "recap_units": []}
                rec_win = recommend_directions(empty_scan, self.catalog, source="metatft", goal="win", limit=5)
                rec_top4 = recommend_directions(empty_scan, self.catalog, source="metatft", goal="top4", limit=5)
                rec_bal = recommend_directions(empty_scan, self.catalog, source="metatft", goal="placement", limit=5)
                # Equal-fit candidates in Stage 1 empty board must obey each chosen goal metric!
                self.assertGreaterEqual(rec_win["candidates"][0]["win_rate"], rec_win["candidates"][1]["win_rate"] - 1e-6)
                self.assertGreaterEqual(rec_top4["candidates"][0]["top4_rate"], rec_top4["candidates"][1]["top4_rate"] - 1e-6)
                self.assertLessEqual(rec_bal["candidates"][0]["avg_placement"], rec_bal["candidates"][1]["avg_placement"] + 1e-6)

                orig_goal = win.state.comp_goal
                try:
                    for g in ("win", "top4", "placement"):
                        win.set_comp_goal(g)
                        self.assertEqual(win.state.comp_goal, g)
                        self.assertEqual(win.quick_lookup.goal(), g)
                        self.assertEqual(win.quick_lookup_overlay.panel.goal(), g)
                    sdlg = QtSettingsDialog(win)
                    self.assertEqual(sdlg.goal_pref_switch.value(), "placement")
                    sdlg.close()
                finally:
                    win.set_comp_goal(orig_goal)

                # 6. Verify Hide-Modal rollback & Left-Pillar 2D auto-sync
                win.owned_augments = ["DA_TheDrop"]
                win._last_auto_aug_round = {
                    "picked": "DA_TheDrop", "choices": ["DA_ItsMeBaby", "DA_TheDrop"],
                    "stage": "4-2", "ts": time.monotonic() - 3.0, "via": "hover_at_close",
                }
                win._active_aug_session = None
                win._apply_board_scan(
                    {"stage": "4-2", "level": 8, "gold": 20, "traits": [], "equipped_items": [],
                     "inventory_items": [], "shop_units": [None] * 5, "recap_units": [],
                     "augment_choices": ["DA_ItsMeBaby", "DA_TheDropGold", "DA_PandorasItemsIIPlusPlus"],
                     "elapsed_ms": 10},
                    self.catalog, restore=False, trigger="auto",
                )
                self.assertNotIn("DA_TheDrop", win.owned_augments)

                # Pillar 2-frame confirmation recovers missed 2-1 augment and upgrades wrong-tier Drop -> Drop II
                win.owned_augments = ["DA_TheDrop"]
                win._pillar_confirm_votes.clear()
                win._user_removed_augments.clear()
                win._recent_modal_choices.clear()
                win._sync_pillar_augments(["DA_Renegade19_HighRolling", "DA_TheDropGold"], self.catalog)
                self.assertNotIn("DA_Renegade19_HighRolling", win.owned_augments)  # 1st frame only
                win._sync_pillar_augments(["DA_Renegade19_HighRolling", "DA_TheDropGold"], self.catalog)
                self.assertIn("DA_Renegade19_HighRolling", win.owned_augments)
                self.assertIn("DA_TheDropGold", win.owned_augments)
                self.assertNotIn("DA_TheDrop", win.owned_augments)

                # Pillar confirming another choice from the same hover_at_close round replaces it in-place (no double-record!)
                win.owned_augments = ["DA_StatsOnStats"]
                win._recent_modal_choices = {"DA_LatentForge", "DA_StatsOnStats", "DA_Omelas"}
                win._last_auto_aug_round = {
                    "picked": "DA_StatsOnStats",
                    "choices": ["DA_LatentForge", "DA_StatsOnStats", "DA_Omelas"],
                    "stage": "2-1",
                    "ts": time.monotonic(),
                    "via": "hover_at_close",
                }
                win._pillar_confirm_votes.clear()
                win._sync_pillar_augments(["DA_LatentForge"], self.catalog)
                self.assertEqual(win.owned_augments, ["DA_LatentForge"])

                # 7. Verify QtQuickAddAugmentDialog finds Mars-text augment via normal Chinese query '掷骰'
                from tft_assistant.qt_ui.dialogs import QtQuickAddAugmentDialog
                qd = QtQuickAddAugmentDialog(self.catalog, owned_ids=[])
                qd._refresh("掷骰")
                found_ids = [qd.list_widget.item(i).data(0x0100) for i in range(qd.list_widget.count())]
                self.assertIn("DA_Renegade19_HighRolling", found_ids)
                qd.close()
            finally:
                win.close()
                app.processEvents()

    def test_mars_text_high_rolling_and_punctuation_ocr_safety(self):
        # Mars-text '丶掷骰犭王人灬' OCR'd as '掷骰王人' must resolve cleanly and rank #1 at 2-1!
        aid, q = _resolve_augment_ocr_detailed("掷骰王人", 0.998, self.catalog)
        self.assertEqual(aid, "DA_Renegade19_HighRolling")
        self.assertEqual(q, 3)

        # Pure punctuation noise must never raise IndexError: list index out of range!
        for noise in ("·", "—", "|", "?!", "丶灬", "   "):
            res_id, res_q = _resolve_augment_ocr_detailed(noise, 0.95, self.catalog)
            self.assertIsNone(res_id)
            self.assertEqual(res_q, 0)

        cmp21 = compare_augments(
            self.catalog,
            ["DA_Renegade19_HighRolling", "DA_Omelas", "DA_ClearMind"],
            "2-1",
            None,
            bridge_academy=True,
        )
        self.assertEqual(cmp21["best"]["id"], "DA_Renegade19_HighRolling")

    def test_stage1_compact_mode_and_capped_shop_highlights(self):
        scan_s1 = {
            "stage": "1-3", "level": 3, "gold": 4,
            "traits": [], "equipped_items": [], "inventory_items": [],
            "inventory_components": {},
            "shop_units": ["DA_Sett19", "DA_Sett19", "DA_Taric19", "DA_Lillia19", "DA_Gnar19"],
            "recap_units": [],
        }
        opener = build_stage1_opener_guide(scan_s1, self.catalog)
        self.assertIsNotNone(opener)
        self.assertLessEqual(len(opener["shop_slots"]), 2)
        payload = build_overlay_payload(scan_s1, self.catalog)
        self.assertTrue(payload.get("stage1_compact"))

        # Stage 2-1 expands full recommendations automatically
        scan_s21 = {**scan_s1, "stage": "2-1"}
        payload21 = build_overlay_payload(scan_s21, self.catalog)
        self.assertFalse(payload21.get("stage1_compact"))
        self.assertFalse(payload21.get("is_stage1"))

        # Stage 1 expanded (force_list=True) still flags is_stage1=True so "+ 补录" stays hidden & "返回极简" renders
        payload_exp = build_overlay_payload(scan_s1, self.catalog, force_list=True)
        self.assertTrue(payload_exp.get("is_stage1"))
        self.assertFalse(payload_exp.get("stage1_compact"))

    def test_audit3_gold_cashout_hover_safety_pillar_dedup_and_stage5_artifact_hide(self):
        # 1) Dynamic pure-gold cashout card ("获得21金币") resolves & compares cleanly
        aid, q = _resolve_augment_ocr_detailed("获得21金币", 1.0, self.catalog)
        self.assertEqual(aid, "SYNTH_GOLD_21")
        self.assertEqual(q, 3)
        self.assertEqual(self.catalog.name(aid), "获得21金币")
        cmp32 = compare_augments(self.catalog, ["SYNTH_GOLD_21", "DA_Omelas", "DA_ClearMind"], "3-2", None)
        self.assertTrue(cmp32["complete"])
        gold_row = next(r for r in cmp32["choices"] if r["id"] == "SYNTH_GOLD_21")
        self.assertEqual(gold_row["name"], "获得21金币")
        self.assertIsNotNone(gold_row["score"])

        # 2) Stage 5+ locked comp with all core items complete auto-hides artifact_line
        from tft_assistant.comp_library import CompLibrary
        mt = CompLibrary(self.catalog, "metatft")
        det = mt.details("431001")
        core_items = []
        for g in det["gear"][:2]:
            for it in g["summary"][:3]:
                core_items.append(it["id"])
        scan_s5 = {
            "stage": "5-3", "level": 9, "gold": 30, "traits": [],
            "equipped_items": core_items + ["DA_Artifact_WitsEnd"],
            "inventory_items": [], "inventory_components": {},
            "shop_units": [None] * 5, "recap_units": [],
        }
        p_s5 = build_overlay_payload(scan_s5, self.catalog, target_comp="431001", library=mt)
        self.assertEqual(p_s5["missing_gear_line"], "核心装备已齐")
        self.assertIsNone(p_s5["artifact_line"])
        self.assertIn("补副C/功能装", p_s5["carousel_line"] or "")
        self.assertNotIn("主坦优先", p_s5["carousel_line"] or "")

        # 2b) Supplemental S19 Manager Emblem resolves & produces concrete breakpoint + holder advice, plus 4-augment chip display
        self.assertEqual(self.catalog.name("DA_Manager19_Emblem"), "经纪人纹章")
        scan_emb = {
            "stage": "4-3", "level": 8, "gold": 33, "traits": [],
            "equipped_items": ["DA_Bodyguard19_Emblem", "DA_Manager19_Emblem"],
            "inventory_items": [], "inventory_components": {},
            "shop_units": [None] * 5, "recap_units": [],
        }
        p_emb_lk = build_overlay_payload(
            scan_emb, self.catalog, target_comp="431031", library=mt,
            owned_augments=["DA_CalculatedLoss", "DA_SpreadingRootsPlus", "DA_SoulAwakening", "DA_19_PyramidScheme"],
        )
        self.assertIn("经纪人纹章", p_emb_lk["emblem_line"] or "")
        self.assertIn("护卫纹章", p_emb_lk["emblem_line"] or "")
        self.assertIn("直开", p_emb_lk["emblem_line"] or "")
        self.assertEqual(len(p_emb_lk["owned_augment_chips"]), 4)

        # 3) Deleted-card hover popup guard & pillar-over-hover dedup
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay

        app = QApplication.instance() or QApplication([])
        ov = QtAdviceOverlay(lambda: None, on_toggle_list=lambda _v: None, on_add_augment=lambda: None)
        try:
            s1_scan = {"stage": "1-3", "level": 3, "gold": 4, "traits": [], "equipped_items": [],
                       "inventory_items": [], "inventory_components": {}, "shop_units": [None] * 5, "recap_units": []}
            p1 = build_overlay_payload(s1_scan, self.catalog, force_list=True)
            ov.update_structured(p1, True, catalog=self.catalog)
            # Queue a hover on a child card, then force a full layout rebuild (destroying the card)
            first_card = ov.structured_layout.itemAt(2).widget()
            ov._card_hover(first_card, p1["default_detail"], True)
            p2 = build_overlay_payload({**s1_scan, "stage": "2-1"}, self.catalog)
            ov.update_structured(p2, True, catalog=self.catalog)
            # Pending hover was cleared; even a forced _fire_hover_popup call must never crash
            self.assertIsNone(ov._pending_hover)
            ov._fire_hover_popup()
        finally:
            ov.close_overlay()
            app.processEvents()

    def test_match7_shop_trailing_dots_and_hover_augment_slot_preservation(self):
        from tft_assistant.board_scanner import _resolve_shop_champion

        # 1) Trailing punctuation speckles on shop labels must still resolve exact champions
        self.assertEqual(_resolve_shop_champion("奈德丽.. .", self.catalog), "DA_Nidalee19")
        self.assertEqual(_resolve_shop_champion("努努和威朗普.·", self.catalog), "DA_Nunu19")
        self.assertEqual(_resolve_shop_champion("努努和威朗普.", self.catalog), "DA_Nunu19")
        self.assertEqual(_resolve_shop_champion("泽丽.", self.catalog), "DA_Zeri19")
        self.assertEqual(_resolve_shop_champion("烈娜塔·戈拉斯克", self.catalog), "DA_RenataGlasc19")

        # 2) Compact augment header avoids clipping '4-2' beside the '刷新中' pill
        aug_payload = build_overlay_payload(
            {
                "stage": "4-2", "level": 7, "gold": 50,
                "augment_choices": ["DA_GainGold", "DA_DuoQueue", "DA_ArcaneViktory"],
                "augment_comparison": compare_augments(
                    self.catalog, ["DA_GainGold", "DA_DuoQueue", "DA_ArcaneViktory"], "4-2", "431007",
                ),
            },
            self.catalog,
        )
        self.assertEqual(aug_payload["hud_badge"], "海克斯 4-2")

        # 3) Transient blank slot from hovering an enlarged augment card preserves prior confirmed ID
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        win = QtApp(start_hotkeys=False)
        try:
            cfg_dir = tempfile.TemporaryDirectory(prefix="tde-audit-cfg-")
            self.addCleanup(cfg_dir.cleanup)
            win._strategy_config_path = lambda: Path(cfg_dir.name) / "config" / "strategy.json"
            win._apply_board_scan(
                {
                    "stage": "4-2", "level": 7, "gold": 60, "traits": [], "equipped_items": [],
                    "inventory_items": [], "shop_units": [None] * 5, "recap_units": [],
                    "augment_choices": ["DA_GainGold", "DA_DuoQueue", "DA_ArcaneViktory"],
                    "elapsed_ms": 10,
                },
                self.catalog, restore=False, trigger="auto",
            )
            self.assertEqual(win._active_aug_session["choices"], ["DA_GainGold", "DA_DuoQueue", "DA_ArcaneViktory"])
            # Next scan: slot 3 occluded by hover -> must keep DA_ArcaneViktory instead of reverting to ''
            win._apply_board_scan(
                {
                    "stage": "4-2", "level": 7, "gold": 60, "traits": [], "equipped_items": [],
                    "inventory_items": [], "shop_units": [None] * 5, "recap_units": [],
                    "augment_choices": ["DA_GainGold", "DA_DuoQueue", ""],
                    "elapsed_ms": 10,
                },
                self.catalog, restore=False, trigger="auto",
            )
            self.assertEqual(win._active_aug_session["choices"], ["DA_GainGold", "DA_DuoQueue", "DA_ArcaneViktory"])
        finally:
            win.close()
            app.processEvents()

    def test_substitute_item_deduction_utility_equivalence_and_stage1_solo_pve(self):
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import craftable_and_carousel

        # 1) Cross-role Armor Sunder equivalence: building 薄暮法袍 (Evenshroud) must deduct 最后的轻语 (Last Whisper)!
        fake_det = {
            "id": "test:sunder",
            "name": "物理测试阵",
            "provider": "TFT Academy",
            "gear": [
                {
                    "unit": {"id": "DA_Vayne19", "name": "薇恩"},
                    "primary": True,
                    "summary": [
                        {"id": "DA_InfinityEdge", "name": "无尽之刃", "components": []},
                        {"id": "DA_LastWhisper", "name": "最后的轻语", "components": []},
                        {"id": "DA_Bloodthirster", "name": "饮血剑", "components": []},
                    ],
                    "choices": [],
                },
                {
                    "unit": {"id": "DA_Braum19", "name": "布隆"},
                    "summary": [
                        {"id": "DA_WarmogsArmor", "name": "狂徒铠甲", "components": [{"id": "DA_Component_GiantsBelt"}]},
                        {"id": "DA_GargoyleStoneplate", "name": "石像鬼石板甲", "components": [{"id": "DA_Component_ChainVest"}]},
                    ],
                    "choices": [],
                },
            ],
        }
        base_scan = {"stage": "3-5", "level": 7, "gold": 30, "equipped_items": [], "inventory_items": [], "inventory_components": {}}
        g0 = craftable_and_carousel(base_scan, fake_det, self.catalog)
        self.assertIn("DA_LastWhisper", [m["id"] for m in g0["missing_items"]])
        self.assertIn("DA_Bloodthirster", [m["id"] for m in g0["missing_items"]])

        # Equipped 薄暮法袍 (tank sunder) + 正义之手 (sustain strict sub) -> BOTH 最后的轻语 & 饮血剑 are deducted!
        sub_scan = {**base_scan, "equipped_items": ["DA_Evenshroud", "DA_HandOfJustice"]}
        g1 = craftable_and_carousel(sub_scan, fake_det, self.catalog)
        missing_ids_1 = [m["id"] for m in g1["missing_items"]]
        self.assertNotIn("DA_LastWhisper", missing_ids_1)
        self.assertNotIn("DA_Bloodthirster", missing_ids_1)
        self.assertIn("DA_InfinityEdge", missing_ids_1)

        # Cross-role MR Shred & Burn equivalence: 离子火花 -> 虚空之杖, 日炎斗篷 -> 莫雷洛秘典
        ap_det = {
            "id": "test:ap_util",
            "name": "法系测试阵",
            "provider": "TFT Academy",
            "gear": [
                {
                    "unit": {"id": "DA_Mel19", "name": "梅尔"},
                    "primary": True,
                    "summary": [
                        {"id": "DA_SpearOfShojin", "name": "朔极之矛", "components": []},
                        {"id": "DA_VoidStaff", "name": "虚空之杖", "components": []},
                        {"id": "DA_Morellonomicon", "name": "莫雷洛秘典", "components": []},
                    ],
                    "choices": [],
                },
            ],
        }
        g_ap = craftable_and_carousel(
            {**base_scan, "equipped_items": ["DA_IonicSpark", "DA_SunfireCape"]},
            ap_det,
            self.catalog,
        )
        ap_missing = [m["id"] for m in g_ap["missing_items"]]
        self.assertNotIn("DA_VoidStaff", ap_missing)
        self.assertNotIn("DA_Morellonomicon", ap_missing)
        self.assertIn("DA_SpearOfShojin", ap_missing)

        # 2) Stage 1 PvE solo creep 1-cost interest hint (only Kennen tagged 单刷1-4; Olaf stays 优质前排)
        s1_scan = {
            "stage": "1-3", "level": 3, "gold": 4,
            "traits": [], "equipped_items": [], "inventory_items": [], "inventory_components": {},
            "shop_units": ["DA_Kennen19", "DA_Olaf19", "DA_Zoe19", "DA_Gnar19", "DA_Varus19"],
            "recap_units": [],
        }
        opener = build_stage1_opener_guide(s1_scan, self.catalog)
        self.assertIsNotNone(opener)
        self.assertIn("单刷1-4吃利息：凯南", opener["banner_line"])
        slot_tags = {s["id"]: s["tag"] for s in opener["shop_slots"]}
        self.assertEqual(slot_tags.get("DA_Kennen19"), "单刷1-4")
        self.assertEqual(slot_tags.get("DA_Olaf19"), "优质前排")

    def test_dual_monitor_mixed_dpi_shop_highlight_coordinates(self):
        from PySide6.QtCore import QRect
        from tft_assistant.qt_ui.shop_highlight import QtShopHighlightOverlay

        class _FakeScreen:
            def __init__(self, x, y, w, h, dpr):
                self._geo = QRect(x, y, w, h)
                self._dpr = dpr
            def geometry(self):
                return self._geo
            def devicePixelRatio(self):
                return self._dpr

        # Scenario 1: Primary 2560x1440 @ 150% + Secondary RIGHT 2560x1440 @ 125% (Qt6 native physical origin x=2560)
        screens_r = [
            _FakeScreen(0, 0, 1707, 960, 1.5),
            _FakeScreen(2560, 0, 2048, 1152, 1.25),
        ]
        # Game maximized on Secondary: shop strip at physical (3160, 1200, 1280, 190)
        lx, ly, lw, lh, dpr = QtShopHighlightOverlay._physical_to_logical(
            3160, 1200, 1280, 190,
            screens=screens_r,
            monitor_rect=(2560, 0, 5120, 1440),
        )
        self.assertEqual(dpr, 1.25)
        self.assertEqual((lx, ly, lw, lh), (3040, 960, 1024, 152))
        # Verify Qt6 inverse physical mapping recovers exact (3160, 1200, 1280, 190)!
        self.assertEqual(2560 + round((lx - 2560) * dpr), 3160)
        self.assertEqual(round(lw * dpr), 1280)

        # Scenario 2: Secondary LEFT 1920x1080 @ 125% (x=-1920) + Primary RIGHT 2560x1440 @ 150%
        screens_l = [
            _FakeScreen(-1920, 0, 1536, 864, 1.25),
            _FakeScreen(0, 0, 1707, 960, 1.5),
        ]
        lx2, ly2, lw2, lh2, dpr2 = QtShopHighlightOverlay._physical_to_logical(
            -1420, 900, 1000, 150,
            screens=screens_l,
            monitor_rect=(-1920, 0, 0, 1080),
        )
        self.assertEqual(dpr2, 1.25)
        self.assertEqual((lx2, ly2, lw2, lh2), (-1520, 720, 800, 120))
        self.assertEqual(-1920 + round((lx2 - (-1920)) * dpr2), -1420)

        # Scenario 3: Secondary RIGHT 1920x1080 @ 100% while Primary is 150%
        screens_100 = [
            _FakeScreen(0, 0, 1707, 960, 1.5),
            _FakeScreen(2560, 0, 1920, 1080, 1.0),
        ]
        lx3, ly3, lw3, lh3, dpr3 = QtShopHighlightOverlay._physical_to_logical(
            3060, 920, 1000, 150,
            screens=screens_100,
            monitor_rect=(2560, 0, 4480, 1080),
        )
        self.assertEqual(dpr3, 1.0)
        self.assertEqual((lx3, ly3, lw3, lh3), (3060, 920, 1000, 150))

    def test_kda_seraphine_emblem_recommends_seraphine_not_ekko(self):
        from tft_assistant.comp_library import CompLibrary

        mt = CompLibrary(self.catalog, "metatft")
        if "431035" not in mt.comps:
            return
        scan = {
            "stage": "3-2", "level": 6, "gold": 30, "traits": [],
            "equipped_items": ["DA_KDA19_Emblem"], "inventory_items": [],
            "inventory_components": {}, "shop_units": [None] * 5, "recap_units": [],
        }
        p = build_overlay_payload(scan, self.catalog, target_comp="431035", library=mt)
        self.assertIn("给萨勒芬妮", p.get("emblem_line") or "")
        self.assertNotIn("给艾克", p.get("emblem_line") or "")
        # Detail panel's static emblem hint should also recommend Seraphine (not a unit already having K/DA or Ekko)
        emblem_tip = (p.get("detail") or {}).get("late_cap", {}).get("emblem_line", "")
        self.assertIn("萨勒芬妮", emblem_tip)

    def test_match8_synth_gold_locked_comp_akali_shop_unique_trait_and_augment_height(self):
        from tft_assistant.board_scanner import _resolve_shop_champion
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import _shop_highlight_slots

        mt = CompLibrary(self.catalog, "metatft")
        target = "431035" if "431035" in mt.comps else next(iter(mt.comps))

        # 1. SYNTH_GOLD_21 with a locked comp must NOT crash with KeyError('pace_bias')
        res = compare_augments(
            self.catalog,
            ["DA_CryMeARiver", "DA_MoneyHungryPlus", "SYNTH_GOLD_21"],
            stage="3-2",
            target=target,
            bridge_academy=True,
            owned_augments=["DA_URF"],
        )
        self.assertEqual(len(res["choices"]), 3)
        gold_row = next(c for c in res["choices"] if c["id"] == "SYNTH_GOLD_21")
        self.assertEqual(gold_row["name"], "获得21金币")

        # 2. Dual-form S19 Akali resolves in shop OCR and highlights for both K/DA and True Damage comps
        self.assertEqual(_resolve_shop_champion("阿卡丽·.", self.catalog), "DA_AkaliKDA19")
        self.assertEqual(_resolve_shop_champion("阿卡丽", self.catalog), "DA_AkaliKDA19")
        shop_scan = {"shop_units": [None, None, None, None, "DA_AkaliKDA19"], "recap_units": []}
        kda_hl = _shop_highlight_slots(shop_scan, ["DA_AkaliKDA19"], [], self.catalog)
        td_hl = _shop_highlight_slots(shop_scan, ["DA_Akali_TrueDamage19"], [], self.catalog)
        self.assertEqual([s["slot"] for s in kda_hl], [4])
        self.assertEqual([s["slot"] for s in td_hl], [4])
        self.assertEqual(td_hl[0]["id"], "DA_Akali_TrueDamage19")

        # 3. Active evolved Seraphine unique traits (明日新星 / 超级巨星) infer Seraphine on board
        if "431035" in mt.comps:
            for trait_id in ("DA_Seraphine19_RisingStarTrait", "DA_Seraphine19_SuperstarTrait"):
                scan = {
                    "stage": "4-6", "level": 7, "gold": 12,
                    "traits": [{"id": trait_id, "name": "明日新星", "count": 1, "active": True}],
                    "equipped_items": [], "inventory_items": [],
                    "inventory_components": {}, "shop_units": [None] * 5, "recap_units": [],
                }
                p = build_overlay_payload(scan, self.catalog, target_comp="431035", library=mt)
                sera = next((u for u in p.get("roster", []) if u["id"] == "DA_Seraphine19_Indie"), None)
                self.assertIsNotNone(sera)
                self.assertTrue(sera["owned"], f"Expected Seraphine owned=True when {trait_id} is active")

        # 4. Switching overlay across locked / shop-hit / augments must NEVER transiently collapse upward to ~52px
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay

        app = QApplication.instance() or QApplication([])
        with patch("tft_assistant.qt_ui.overlay.save_overlay_prefs", side_effect=lambda p, *a, **kw: p):
            ov = QtAdviceOverlay(lambda: None)
            if ov.collapsed:
                ov.toggle_collapsed()
            observed_heights = []
            orig_resize = ov.resize

            def _track_resize(w, h=None):
                hh = w.height() if h is None else h
                if not ov.collapsed:
                    observed_heights.append(hh)
                return orig_resize(w) if h is None else orig_resize(w, h)

            ov.resize = _track_resize
            try:
                locked_payload = build_overlay_payload(
                    {
                        "stage": "4-1", "level": 7, "gold": 20, "traits": [],
                        "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "shop_units": [None] * 5, "recap_units": [],
                    },
                    self.catalog,
                    target_comp=target,
                    library=mt,
                )
                ov.update_structured(locked_payload, show=True, catalog=self.catalog)
                app.processEvents()
                locked_shop_payload = build_overlay_payload(
                    {
                        "stage": "4-1", "level": 7, "gold": 20, "traits": [],
                        "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "shop_units": ["DA_Seraphine19_Indie", None, None, None, None], "recap_units": [],
                    },
                    self.catalog,
                    target_comp=target,
                    library=mt,
                )
                ov.update_structured(locked_shop_payload, show=True, catalog=self.catalog)
                app.processEvents()
                aug_payload = build_overlay_payload(
                    {
                        "stage": "4-2", "level": 7, "gold": 20, "traits": [],
                        "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "shop_units": [None] * 5, "recap_units": [],
                        "augment_choices": ["DA_MoneyMonsoon", "DA_CryMeARiver", "SYNTH_GOLD_21"],
                    },
                    self.catalog,
                    target_comp=target,
                    library=mt,
                )
                ov.update_structured(aug_payload, show=True, catalog=self.catalog)
                app.processEvents()
                self.assertGreaterEqual(ov.height(), 150)
                self.assertTrue(observed_heights)
                self.assertGreaterEqual(
                    min(observed_heights), 150,
                    f"Overlay transiently collapsed upward during update: heights={observed_heights}",
                )
                # Collapse & expand roundtrip should still shrink cleanly and restore cleanly
                ov.toggle_collapsed()
                app.processEvents()
                self.assertLessEqual(ov.height(), 60)
                ov.toggle_collapsed()
                app.processEvents()
                self.assertGreaterEqual(ov.height(), 150)
            finally:
                ov.close_overlay()

    def test_scarce_carry_component_caution_and_instant_augment_reroll_drain(self):
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import craftable_and_carousel

        mt = CompLibrary(self.catalog, "metatft")
        # Construct a clean synthetic comp where 主C needs Guinsoo (Bow+Rod) and 主坦 needs Sunfire (Vest+Belt) + Titans (Bow+Vest).
        # Holding 1 Bow + 1 Vest -> crafting Titans for 主坦 consumes the scarce Bow needed by 主C's Guinsoo!
        details = {
            "id": "synthetic_guard",
            "name": "测试防手滑阵",
            "pace_badge": "速8",
            "gear": [
                {
                    "primary": True,
                    "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                    "summary": [{
                        "id": "DA_GuinsoosRageblade",
                        "name": "鬼索的狂暴之刃",
                        "components": [
                            {"id": "DA_Component_RecurveBow", "name": "反曲之弓"},
                            {"id": "DA_Component_NeedlesslyLargeRod", "name": "无用大棒"},
                        ],
                    }],
                },
                {
                    "unit": {"id": "DA_Yorick19", "name": "约里克"},
                    "summary": [{
                        "id": "DA_TitansResolve",
                        "name": "泰坦的坚决",
                        "components": [
                            {"id": "DA_Component_RecurveBow", "name": "反曲之弓"},
                            {"id": "DA_Component_ChainVest", "name": "锁子甲"},
                        ],
                    }],
                },
            ],
        }
        scan = {
            "stage": "2-5", "level": 5, "gold": 20,
            "inventory_components": {"DA_Component_RecurveBow": 1, "DA_Component_ChainVest": 1},
            "equipped_items": [], "inventory_items": [],
        }
        hints = craftable_and_carousel(scan, details, self.catalog)
        self.assertTrue(hints["craftable_now"])
        self.assertIn("防手滑", hints.get("craft_caution_line") or "")
        self.assertIn("鬼索的狂暴之刃", hints.get("craft_caution_line") or "")
        self.assertIn("反曲之弓", hints.get("craft_caution_line") or "")

        # Verify instant augment reroll drain updates active augment session & last_board_scan without full scan
        from tft_assistant.qt_ui.app import QtApp
        import queue

        dummy = QtApp.__new__(QtApp)
        dummy.closed = False
        dummy.capture_generation = 7
        dummy.aug_reroll_busy = True
        dummy.aug_reroll_results = queue.Queue()
        dummy._active_aug_session = {"stage": "3-2", "choices": ["DA_URF", "DA_CryMeARiver", "DA_MoneyMonsoon"]}
        dummy._recent_modal_choices = set()
        dummy.last_board_scan = {"stage": "3-2", "augment_choices": ["DA_URF", "DA_CryMeARiver", "DA_MoneyMonsoon"]}
        dummy.last_board_scan_time = 0.0
        dummy.ranking_catalog = self.catalog
        dummy.catalog = self.catalog
        updated = []
        dummy.update_overlay = lambda: updated.append(True)

        rerolled = ["DA_URF", "DA_19_PyramidScheme", "DA_MoneyMonsoon"]
        dummy.aug_reroll_results.put((
            {"augment_choices": rerolled, "augment_readings": [], "aug_raw": {}, "elapsed_ms": 92.4},
            7, 100.0, None,
        ))
        dummy.drain_aug_reroll_scan()
        self.assertFalse(dummy.aug_reroll_busy)
        self.assertEqual(dummy._active_aug_session["choices"], rerolled)
        self.assertEqual(dummy.last_board_scan["augment_choices"], rerolled)
        self.assertEqual(len(updated), 1)

    def test_recap_grid_interpolation_recovers_skipped_viego_and_bottom_shyvana(self):
        import hashlib
        from PIL import Image, ImageDraw
        from tft_assistant.recap import RecapRecognizer, portrait_rows
        from tft_assistant.unit_identity import reference_directory

        rec = RecapRecognizer(self.catalog)
        folder = reference_directory(self.catalog)
        # Render a synthetic 1920x1080 dark right-side recap column with 4 champions:
        # Karthus (row 0), Viego (row 1, NO outer border -> tests interior gap interpolation!),
        # Olaf (row 2), Shyvana (row 3, NO outer border -> tests downward grid probing!).
        w, h = 1920, 1080
        canvas = Image.new("RGB", (w, h), (30, 50, 80))
        draw = ImageDraw.Draw(canvas)
        # Dark recap panel background on the right
        draw.rectangle((w - 260, int(h * 0.30), w - 10, int(h * 0.72)), fill=(18, 22, 30))
        picks = [
            ("DA_Karthus19", True),
            ("DA_Viego19", False),
            ("DA_Olaf19", True),
            ("DA_Shyvana19", False),
        ]
        x0 = w - round(h * 0.145)
        size = 34
        step = 48
        y0 = int(h * 0.36)
        for idx, (uid, draw_border) in enumerate(picks):
            y = y0 + idx * step
            p = folder / (hashlib.sha256(uid.encode()).hexdigest()[:20] + ".png")
            icon = Image.open(p).convert("RGB").resize((size, size))
            if draw_border:
                draw.rectangle((x0 - 2, y - 2, x0 + size + 1, y + size + 1), outline=(210, 165, 95), width=2)
            canvas.paste(icon, (x0, y))
        boxes, err = portrait_rows(canvas)
        self.assertIsNone(err)
        self.assertGreaterEqual(len(boxes), 4)
        res = rec.read(canvas)
        matched_ids = {r["id"] for r in res["rows"] if r["status"] == "matched"}
        self.assertIn("DA_Karthus19", matched_ids)
        self.assertIn("DA_Viego19", matched_ids)
        self.assertIn("DA_Olaf19", matched_ids)
        self.assertIn("DA_Shyvana19", matched_ids)

    def test_match10_trait_solver_parse_trait_starvation_armory_exit_pillar_replace_and_late_rhythm(self):
        import queue
        import time
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.board_scanner import _parse_trait, _resolve_shop_champion
        from tft_assistant.overlay_model import _infer_board_ids, pacing_advice
        from tft_assistant.s19_mechanics import infer_board_units_from_traits, load_s19_mechanics
        from tft_assistant.qt_ui.app import QtApp

        # 1) _parse_trait: omitted '1' on left rail must be count=1 (active=True for 1/1 unique, False for 1/2)
        t_garen = _parse_trait("合成器浪潮", 0.96, self.catalog)
        self.assertIsNotNone(t_garen)
        self.assertEqual(t_garen["count"], 1)
        self.assertTrue(t_garen["active"])
        t_sera = _parse_trait("明日新星", 0.95, self.catalog)
        self.assertIsNotNone(t_sera)
        self.assertEqual(t_sera["count"], 1)
        self.assertTrue(t_sera["active"])
        t_swift = _parse_trait("迅击鼓手", 0.94, self.catalog)
        self.assertIsNotNone(t_swift)
        self.assertEqual(t_swift["count"], 1)
        self.assertFalse(t_swift["active"])
        # Trailing colon / fullwidth punctuation on 1-char champion name ('蔚:')
        self.assertEqual(_resolve_shop_champion("蔚:", self.catalog), "DA_Vi19")
        self.assertEqual(_resolve_shop_champion("蔚：", self.catalog), "DA_Vi19")

        # 2) Exact Trait-to-Champion Solver: Match-10 Stage 4-5 (6 units, NO Damage Recap, NO prior)
        mech = load_s19_mechanics()
        by_name = {v["name"]: k for k, v in mech["traits"].items()}
        traits_45 = [
            {"id": "DA_Seraphine19_RisingStarTrait", "count": 1, "active": True},
            {"id": by_name["高能流行"], "count": 4, "active": True},
            {"id": by_name["主唱"], "count": 2, "active": True},
            {"id": by_name["法师"], "count": 2, "active": True},
            {"id": by_name["编舞师"], "count": 1, "active": False},
            {"id": by_name["迅击鼓手"], "count": 1, "active": False},
            {"id": by_name["音乐制作人"], "count": 1, "active": False},
            {"id": by_name["摇滚恶魔"], "count": 1, "active": False},
        ]
        res_45 = infer_board_units_from_traits(traits_45, level=6)
        self.assertEqual(res_45["mode"], "exact")
        self.assertEqual(
            res_45["certain"],
            {"DA_Kobuko19", "DA_Ziggs19", "DA_Tristana19", "DA_Swain19", "DA_Lulu19", "DA_Seraphine19_Indie"},
        )

        # 3) Overflow-aware Trait Solver: Match-10 Stage 6-3 (9 units, NO Damage Recap, '2+' hidden inactive traits!)
        traits_63 = [
            {"id": by_name["高能流行"], "count": 5, "active": True},
            {"id": by_name["合成器浪潮"], "count": 1, "active": True},
            {"id": by_name["气氛大王"], "count": 1, "active": True},
            {"id": "DA_Seraphine19_SuperstarTrait", "count": 1, "active": True},
            {"id": by_name["马里亚奇"], "count": 1, "active": True},
            {"id": by_name["编舞师"], "count": 3, "active": True},
            {"id": by_name["主唱"], "count": 2, "active": True},
            {"id": by_name["法师"], "count": 2, "active": True},
            {"id": by_name["迅击鼓手"], "count": 1, "active": False},
        ]
        locked_roster = {
            "DA_Kobuko19", "DA_Seraphine19_Indie", "DA_Ziggs19", "DA_Teemo19",
            "DA_Garen19", "DA_Swain19", "DA_Tristana19", "DA_Lulu19",
        }
        inferred_63 = _infer_board_ids({"stage": "6-3", "level": 9, "traits": traits_63, "recap_units": []}, preferred_ids=locked_roster)
        self.assertTrue(locked_roster.issubset(inferred_63))
        self.assertIn("DA_Nidalee19", inferred_63)

        # 4) BoardScanStabilizer recap persistence when Damage Recap panel closes, and pruning when trait vanishes
        stab = BoardScanStabilizer()
        s1 = stab.stabilize({
            "stage": "6-1", "level": 8,
            "traits": traits_63,
            "recap_units": [{"id": "DA_Kobuko19", "name": "可酷伯", "stars": 3, "stars_known": True}],
        }, now_ts=100.0)
        self.assertEqual(len(s1["recap_units"]), 1)
        # 40s later (past 18s frame window), Damage Recap closed -> Kobuko still preserved because traits still match!
        s2 = stab.stabilize({"stage": "6-3", "level": 9, "traits": traits_63, "recap_units": []}, now_ts=140.0)
        self.assertTrue(any(u["id"] == "DA_Kobuko19" for u in s2["recap_units"]))
        # If player sells Kobuko and 高能流行 disappears -> pruned cleanly!
        s3 = stab.stabilize({
            "stage": "6-4", "level": 9,
            "traits": [{"id": by_name["法师"], "count": 2, "active": True}],
            "recap_units": [],
        }, now_ts=150.0)
        self.assertFalse(any(u["id"] == "DA_Kobuko19" for u in s3["recap_units"]))

        # 5) Late-game reroll rhythm advice at Level 9 Stage 6-3 must NOT say "5级慢D" or "存 50 利息"
        rhy = pacing_advice("6-3", 9, 3, "5级赌狗", "高能流行·可酷伯")
        self.assertNotIn("5级", rhy)
        self.assertNotIn("50 利息", rhy)

        # 6) Instant Armory auto-exit when shop reappears + no starvation + pillar tier-sibling replaces hover guess
        dummy = QtApp.__new__(QtApp)
        dummy.closed = False
        dummy.capture_generation = 1
        dummy.shop_scan_busy = True
        dummy.board_scan_busy = False
        dummy.busy = False
        dummy.auto_board_scan = True
        dummy.detected_layout = "pvp"
        dummy.shop_scan_results = queue.Queue()
        dummy._last_shop_activity_ts = 0.0
        dummy._last_armory_trigger_ts = 0.0
        dummy.last_board_scan_time = time.monotonic() - 10.0
        dummy.last_auto_board_attempt = 0.0
        dummy.last_board_scan = {
            "stage": "4-2", "level": 6,
            "armory_kind": "artifact",
            "armory_choices": ["DA_Artifact_LightshieldCrest", "DA_Artifact_Mittens", "DA_Artifact_EternalPact", "DA_Artifact_NavoriFlickerblade"],
            "artifact_choices": ["DA_Artifact_LightshieldCrest", "DA_Artifact_Mittens", "DA_Artifact_EternalPact", "DA_Artifact_NavoriFlickerblade"],
            "shop_units": [None, None, None, None, None],
        }
        dummy.unlocked_champions = set()
        dummy.stage1_bought_counts = {}
        dummy._track_stage1_shop_purchases = lambda *a, **k: None
        dummy._record_unlocked_champions = lambda *a, **k: None
        dummy.ranking_catalog = self.catalog
        dummy.catalog = self.catalog

        # Normal 5-card shop returns -> instantly clears armory_choices!
        dummy.shop_scan_results.put((
            ["DA_Tristana19", "DA_Renata19", "DA_Qiyana19", "DA_Zoe19", "DA_Kennen19"],
            ["崔丝塔娜", "烈娜塔·戈拉斯克", "奇亚娜", "佐伊", "凯南"],
            "pvp", 40.0, 1, None,
        ))
        dummy.drain_shop_scan()
        self.assertNotIn("armory_choices", dummy.last_board_scan)
        self.assertNotIn("artifact_choices", dummy.last_board_scan)

        # Pillar tier-sibling (DA_BandOfThievesIIPlus) replaces wrong 3-2 hover_at_close guess (DA_ChampDeliveryPlus)!
        dummy.owned_augments = ["DA_Warpath", "DA_ChampDeliveryPlus"]
        dummy._user_removed_augments = set()
        dummy._pillar_confirm_votes = {}
        dummy._recent_modal_choices = {"DA_BandOfThieves", "DA_Recombobulator", "DA_ChampDeliveryPlus"}
        dummy._last_auto_aug_round = {
            "picked": "DA_ChampDeliveryPlus",
            "choices": ["DA_BandOfThieves", "DA_Recombobulator", "DA_ChampDeliveryPlus"],
            "stage": "3-2",
            "via": "hover_at_close",
        }
        dummy._pending_aug_pick = None
        dummy.state = type("S", (), {"augments": []})()
        dummy._save_active_match_state = lambda: None
        dummy.last_direction_sig = "sig"
        # Two pillar confirmations for DA_BandOfThievesIIPlus (tier sibling of DA_BandOfThieves)
        dummy._sync_pillar_augments(["DA_BandOfThievesIIPlus"], self.catalog)
        dummy._sync_pillar_augments(["DA_BandOfThievesIIPlus"], self.catalog)
        self.assertEqual(dummy.owned_augments, ["DA_Warpath", "DA_BandOfThievesIIPlus"])

    def test_carousel_instant_slam_fast9_econ_symmetry_and_low_hp_survival_mode(self):
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.lookup import compare_augments
        from tft_assistant.overlay_model import craftable_and_carousel, pacing_advice

        # 1) Carousel priority: 主C needs 3x BF Sword items and holds [Gloves, Cloak, Bow] (ready to instant-slam!),
        #    while 主坦 needs Warmogs (Belt+Belt) + Sunfire (Belt+Vest) + Bramble (Vest+Vest) with 0 instant slams.
        #    BF Sword MUST rank #1 with instant_item populated (NEVER un-craftable Belt/Vest!).
        recipes = (self.catalog.pack.get("academy") or {}).get("recipes") or self.catalog.pack.get("recipes", {})

        def _mk_item(iid: str, nm: str) -> dict:
            return {
                "id": iid,
                "name": nm,
                "components": [{"id": c, "name": self.catalog.name(c)} for c in (recipes.get(iid) or ())],
            }

        details = {
            "id": "synthetic_bf_carousel",
            "name": "测试大剑选秀阵",
            "pace_badge": "速8",
            "gear": [
                {
                    "primary": True,
                    "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                    "summary": [
                        _mk_item("DA_InfinityEdge", "无尽之刃"),
                        _mk_item("DA_Bloodthirster", "饮血剑"),
                        _mk_item("DA_GiantSlayer", "巨人杀手"),
                    ],
                },
                {
                    "unit": {"id": "DA_Yorick19", "name": "约里克"},
                    "summary": [
                        _mk_item("DA_WarmogsArmor", "狂徒铠甲"),
                        _mk_item("DA_SunfireCape", "日炎斗篷"),
                        _mk_item("DA_BrambleVest", "棘刺背心"),
                    ],
                },
            ],
        }
        scan_norm = {
            "stage": "3-4", "level": 6, "gold": 40, "hp": 76,
            "inventory_components": {
                "DA_Component_SparringGloves": 1,
                "DA_Component_NegatronCloak": 1,
                "DA_Component_RecurveBow": 1,
            },
            "equipped_items": [], "inventory_items": [],
        }
        hints_norm = craftable_and_carousel(scan_norm, details, self.catalog)
        self.assertTrue(hints_norm["carousel_components"])
        top_pick = hints_norm["carousel_components"][0]
        self.assertEqual(top_pick["id"], "DA_Component_BFSword")
        self.assertTrue(top_pick.get("instant_item"))

        # 2) Low-HP emergency survival mode (hp=24 at Stage 4-2):
        #    - pacing_advice overrides Fast-9/save-gold into emergency roll-down survival advice
        #    - craftable_and_carousel bypasses "防手滑" and surfaces "应合尽合" emergency slam advice
        rhy_low = pacing_advice("4-5", 7, 45, "速9", "五杀·莫德凯撒", hp=23)
        self.assertIn("残血锁血", rhy_low)
        self.assertIn("23", rhy_low)

        scan_low = {
            "stage": "4-2", "level": 7, "gold": 32, "hp": 24,
            "inventory_components": {
                "DA_Component_ChainVest": 1,
                "DA_Component_NegatronCloak": 1,
                "DA_Component_SparringGloves": 1,
            },
            "equipped_items": [], "inventory_items": [],
        }
        hints_low = craftable_and_carousel(scan_low, details, self.catalog)
        caution = hints_low.get("craft_caution_line") or ""
        self.assertIn("残血锁血", caution)
        self.assertIn("应合尽合", caution)

        # 3) Fast-9 0-econ symmetry at 3-2 (already took 1 combat augment at 2-1 -> boost econ/XP strongly!)
        #    AND Low-HP (hp=24) guard penalizes slow econ while boosting combat!
        mt = CompLibrary(self.catalog, "metatft")
        fast9_cid = next(
            (c["id"] for c in mt.entries() if "速9" in str(mt.details(c["id"]).get("pace_badge") or "")),
            None,
        )
        if fast9_cid:
            # Find one pure/fast_level econ augment and one generic combat augment present in catalog
            aug_map = self.catalog.entities.get("augments") or {}
            econ_id = next((k for k in ("DA_Epoch", "DA_PatientStudy", "DA_RichGetRicher", "DA_HedgeFund", "DA_MoneyMonsoon") if k in aug_map), None)
            combat_id = next((k for k in ("DA_TonsOfStatsI", "DA_HealingOrbsII", "DA_CyberneticUplink_Gold") if k in aug_map), None)
            if econ_id and combat_id:
                cmp_healthy = compare_augments(
                    self.catalog, [econ_id, combat_id, ""], "3-2", fast9_cid,
                    scan={"stage": "3-2", "level": 6, "hp": 82},
                    owned_augments=[combat_id],
                )
                by_h = {c["id"]: c for c in cmp_healthy["choices"]}
                self.assertGreater(by_h[econ_id]["comp_delta"], 0.8)

                cmp_lowhp = compare_augments(
                    self.catalog, [econ_id, combat_id, ""], "3-2", fast9_cid,
                    scan={"stage": "3-2", "level": 6, "hp": 24},
                    owned_augments=[combat_id],
                )
                by_l = {c["id"]: c for c in cmp_lowhp["choices"]}
                self.assertGreater(by_l[combat_id]["comp_delta"], by_h[combat_id]["comp_delta"])
                self.assertLess(by_l[econ_id]["comp_delta"], by_h[econ_id]["comp_delta"])

        # 4) BoardScanStabilizer preserves HP across dimmed frames (e.g. Augment modal / Carousel)
        stab = BoardScanStabilizer()
        s1 = stab.stabilize({"stage": "4-1", "level": 7, "gold": 40, "hp": 28, "traits": []}, now_ts=10.0)
        self.assertEqual(s1["hp"], 28)
        s2 = stab.stabilize({"stage": "4-2", "level": 7, "gold": 40, "hp": None, "traits": []}, now_ts=40.0)
        self.assertEqual(s2["hp"], 28)

    def test_instant_2star_stop_highlight_via_buy_count_external_copy_and_manual_toggle(self):
        from tft_assistant.overlay_model import _confirmed_unit_stars, _shop_highlight_slots
        from tft_assistant.qt_ui.app import QtApp

        # Full-match zero-false-positive purchase counter + external board copies + manual portrait toggle
        dummy = QtApp.__new__(QtApp)
        dummy.match_bought_counts = {}
        dummy.external_unit_copies = {}
        dummy.inferred_unit_stars = {}
        dummy.manual_unit_stars = {}
        dummy._prev_match_shop = None
        dummy._prev_match_upgrade_slots = [False] * 5
        dummy._match_counted_slots = {}
        dummy.last_board_scan = {"shop_units": [], "recap_units": []}
        dummy.ranking_catalog = self.catalog
        dummy.catalog = self.catalog
        dummy.set_status = lambda msg: None
        dummy.update_overlay = lambda: None

        # Case A (Match 11 Regression): Buying ONLY 1 copy MUST NEVER falsely mark 2★ even if click-flash sets upgrade_glow=True!
        dummy._track_match_shop_purchases(
            ["DA_Zoe19", "DA_Jinx19", "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"],
            [False, True, False, False, False],
        )
        changed = dummy._track_match_shop_purchases(
            ["DA_Zoe19", None, "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"],
            [False, False, False, False, False],
        )
        self.assertFalse(changed)
        self.assertEqual(dummy.inferred_unit_stars.get("DA_Jinx19"), None)

        # Case B: External copy on board (orb/carousel, 0 shop buys) + 2 shop buys = 3 copies -> INSTANT 2★!
        dummy._record_external_board_copies({"recap_units": [{"id": "DA_Swain19", "stars": 1, "stars_known": True}]})
        self.assertEqual(dummy.external_unit_copies.get("DA_Swain19"), 1)
        for _ in range(2):
            dummy._track_match_shop_purchases(["DA_Zoe19", "DA_Swain19", "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"])
            dummy._track_match_shop_purchases(["DA_Zoe19", None, "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"])
            dummy._track_match_shop_purchases(["DA_Ahri19", "DA_Vi19", "DA_Jinx19", "DA_Sona19", "DA_Ekko19"])
        self.assertEqual(dummy.inferred_unit_stars.get("DA_Swain19"), 2)

        # Verify shop highlight immediately stops for non-3-star DA_Swain19 while keeping 1-buy DA_Jinx19 lit!
        dummy._inject_unit_star_overrides(dummy.last_board_scan)
        dummy.last_board_scan["shop_units"] = ["DA_Swain19", "DA_Jinx19", None, None, None]
        hl = _shop_highlight_slots(
            dummy.last_board_scan,
            roster_ids=["DA_Swain19", "DA_Jinx19"],
            three_star_ids=[],
            catalog=self.catalog,
        )
        hl_ids = [s["id"] for s in hl]
        self.assertNotIn("DA_Swain19", hl_ids)
        self.assertIn("DA_Jinx19", hl_ids)

        # Case C: Buy 3 normal Garens across 3 rolls -> INSTANT 2★ via buy_count >= 3!
        for _ in range(3):
            dummy._track_match_shop_purchases(["DA_Zoe19", "DA_Garen19", "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"])
            dummy._track_match_shop_purchases(["DA_Zoe19", None, "DA_Kennen19", "DA_Gnar19", "DA_Lulu19"])
            dummy._track_match_shop_purchases(["DA_Ahri19", "DA_Vi19", "DA_Jinx19", "DA_Sona19", "DA_Ekko19"])
        self.assertEqual(dummy.inferred_unit_stars.get("DA_Garen19"), 2)

        # Case D: 1-click manual portrait toggle resumes highlighting (1★) or forces stop (2★)
        dummy.toggle_manual_unit_star("DA_Swain19", is_three_star=False)
        self.assertEqual(_confirmed_unit_stars(dummy.last_board_scan).get("DA_Swain19"), 1)
        dummy.toggle_manual_unit_star("DA_Swain19", is_three_star=False)
        self.assertEqual(_confirmed_unit_stars(dummy.last_board_scan).get("DA_Swain19"), 2)

    def test_comp_pool_augment_guard_unlocked_econ_balance_and_anti_hoarding_tempo_slams(self):
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.lookup import compare_augments, hero_augment_unlock
        from tft_assistant.overlay_model import craftable_and_carousel

        mt = CompLibrary(self.catalog, "metatft")
        # Pick 2 Fast-8/9 comps as the user's fixed Comp Pool (excluding any Hero Augment comp)
        fast_pool = [
            c["id"] for c in mt.entries()
            if any(k in str(mt.details(c["id"]).get("pace_badge") or "") for k in ("速8", "速9"))
        ][:3]
        self.assertTrue(fast_pool)

        # 1) Hero Augment outside the user's fixed Comp Pool must be penalized & tagged "不在推荐池"
        hero_aug_id = None
        for aid in (self.catalog.entities.get("augments") or {}):
            u = hero_augment_unlock(self.catalog, aid)
            if u and str(u.get("id")) not in set(fast_pool):
                hero_aug_id = aid
                break
        aug_map = self.catalog.entities.get("augments") or {}
        econ_id = next((k for k in ("DA_Epoch", "DA_PatientStudy", "DA_RichGetRicher", "DA_HedgeFund", "DA_MoneyMonsoon") if k in aug_map), None)
        combat_id = next((k for k in ("DA_TonsOfStatsI", "DA_HealingOrbsII", "DA_CyberneticUplink_Gold") if k in aug_map), None)
        if hero_aug_id and econ_id and combat_id:
            cmp_pool = compare_augments(
                self.catalog, [hero_aug_id, econ_id, combat_id], "2-1", None,
                scan={"stage": "2-1", "level": 4, "hp": 100},
                allowed_comps=set(fast_pool),
            )
            by_id = {c["id"]: c for c in cmp_pool["choices"]}
            self.assertEqual(by_id[hero_aug_id]["fit_tag"], "不在推荐池")
            self.assertLessEqual(by_id[hero_aug_id]["comp_delta"], -1.5)
            # Unlocked 2-1 with Fast-8/9 pool gives econ strong positive adjustment
            self.assertGreaterEqual(by_id[econ_id]["comp_delta"], 0.65)

        # 2) Unlocked 3-2 after taking 1 combat augment at 2-1 -> econ gets >= +0.55 even without locking a comp!
        if econ_id and combat_id:
            cmp_32 = compare_augments(
                self.catalog, [econ_id, combat_id, ""], "3-2", None,
                scan={"stage": "3-2", "level": 6, "hp": 84},
                owned_augments=[combat_id],
            )
            by_32 = {c["id"]: c for c in cmp_32["choices"]}
            self.assertGreaterEqual(by_32[econ_id]["comp_delta"], 0.55)

        # 3) Anti-hoarding tempo slam: 4 raw components on bench in Stage 2-5 with NO exact BiS craftable
        #    -> proactively suggests slamming a substitute/tempo item ("合过渡保血") instead of hoarding!
        recipes = (self.catalog.pack.get("academy") or {}).get("recipes") or self.catalog.pack.get("recipes", {})
        def _mk(iid, nm):
            return {"id": iid, "name": nm, "components": [{"id": c, "name": self.catalog.name(c)} for c in (recipes.get(iid) or ())]}
        det = {
            "id": "synthetic_hoard",
            "name": "测试防屯装备阵",
            "pace_badge": "速8",
            "gear": [
                {"primary": True, "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                 "summary": [_mk("DA_InfinityEdge", "无尽之刃"), _mk("DA_GiantSlayer", "巨人杀手")]},
                {"unit": {"id": "DA_Yorick19", "name": "约里克"},
                 "summary": [_mk("DA_WarmogsArmor", "狂徒铠甲")]},
            ],
        }
        # Bench has 4 components: Vest + Cloak + Tear + Rod (none forms IE/GS/Warmogs, yet Gargoyle/Adaptive/Ionic are slam-able!)
        scan_hoard = {
            "stage": "2-5", "level": 5, "gold": 30, "hp": 86,
            "inventory_components": {
                "DA_Component_ChainVest": 1,
                "DA_Component_NegatronCloak": 1,
                "DA_Component_TearOfTheGoddess": 1,
                "DA_Component_NeedlesslyLargeRod": 1,
            },
            "equipped_items": [], "inventory_items": [],
        }
        h_hoard = craftable_and_carousel(scan_hoard, det, self.catalog)
        self.assertEqual(h_hoard["craftable_now"], [])
        self.assertIn("合过渡保血", h_hoard.get("tempo_slam_line") or "")
        self.assertIn("4 件散件", h_hoard.get("tempo_slam_line") or "")

    def test_match11_special_augments_recommend_comps_lotus_skips_ie_jg_and_anvil_gap_interp(self):
        from PIL import Image, ImageDraw
        from tft_assistant.artifact_anvil import locate_anvil_icon_row
        from tft_assistant.artifacts import compare_armory_choices
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.lookup import compare_augments
        from tft_assistant.overlay_model import build_overlay_payload, craftable_and_carousel, pacing_advice

        # 1) Prismatic Quest / Trait Emblem augments directly recommend matching comps on augment cards!
        cmp_res = compare_augments(
            self.catalog,
            ["DA_19_IonicSparkPrismaticTour", "DA_19_PentakillPrismaticTour", "DA_JeweledLotus_II"],
            "2-1",
            None,
            scan={"stage": "2-1", "level": 4, "hp": 100},
        )
        by_id = {c["id"]: c for c in cmp_res["choices"]}
        ionic_line = by_id["DA_19_IonicSparkPrismaticTour"].get("recommended_comps_line") or ""
        penta_line = by_id["DA_19_PentakillPrismaticTour"].get("recommended_comps_line") or ""
        lotus_line = by_id["DA_JeweledLotus_II"].get("recommended_comps_line")
        self.assertIn("🎯 推荐走：", ionic_line)
        self.assertIn("离子火花", ionic_line)
        self.assertIn("🎯 推荐走：", penta_line)
        self.assertIn("五杀", penta_line)
        # Generic non-special augment should NOT spam a recommended comp line
        self.assertIsNone(lotus_line)

        # Verify overlay payload carries recommended_comps_line on augment cards
        payload_aug = build_overlay_payload(
            {"stage": "2-1", "augment_choices": ["DA_19_IonicSparkPrismaticTour", "DA_JeweledLotus_II", "DA_19_KDACrown"]},
            self.catalog,
        )
        self.assertEqual(payload_aug["mode"], "augments")
        aug_items = {it["id"]: it for it in payload_aug["items"]}
        self.assertIn("离子火花", aug_items["DA_19_IonicSparkPrismaticTour"].get("recommended_comps_line") or "")
        self.assertIn("K/DA", aug_items["DA_19_KDACrown"].get("recommended_comps_line") or "")

        # 2) Owning Jeweled Lotus I/II skips & substitutes IE and JG across gear crafting, carousel & armory!
        recipes = (self.catalog.pack.get("academy") or {}).get("recipes") or self.catalog.pack.get("recipes", {})
        def _mk(iid, nm):
            return {"id": iid, "name": nm, "components": [{"id": c, "name": self.catalog.name(c)} for c in (recipes.get(iid) or ())]}
        det_crit = {
            "id": "synthetic_crit_comp",
            "name": "测试双爆阵",
            "pace_badge": "速9",
            "gear": [
                {
                    "primary": True,
                    "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                    "summary": [_mk("DA_GuinsoosRageblade", "鬼索的狂暴之刃"), _mk("DA_InfinityEdge", "无尽之刃"), _mk("DA_JeweledGauntlet", "珠光护手")],
                    "choices": [_mk("DA_GuinsoosRageblade", "鬼索的狂暴之刃"), _mk("DA_InfinityEdge", "无尽之刃"), _mk("DA_GiantSlayer", "巨人杀手"), _mk("DA_Deathblade", "死亡之刃")],
                },
            ],
        }
        scan_crit = {
            "stage": "4-2", "level": 8, "gold": 20, "hp": 60,
            "inventory_components": {
                "DA_Component_BFSword": 1,
                "DA_Component_SparringGloves": 1,
                "DA_Component_NeedlesslyLargeRod": 1,
            },
            "equipped_items": ["DA_GuinsoosRageblade"],
            "inventory_items": [],
        }
        # Without Lotus -> recommends crafting IE & JG
        h_no_lotus = craftable_and_carousel(scan_crit, det_crit, self.catalog, owned_augments=[])
        miss_no = {m["id"] for m in h_no_lotus["missing_items"]}
        self.assertIn("DA_InfinityEdge", miss_no)
        self.assertIn("DA_JeweledGauntlet", miss_no)

        # With Jeweled Lotus II -> IE and JG are replaced with pure scaling alternatives (never recommended!)
        h_lotus = craftable_and_carousel(scan_crit, det_crit, self.catalog, owned_augments=["DA_JeweledLotus_II"])
        miss_yes = {m["id"] for m in h_lotus["missing_items"]}
        craft_yes = {c["id"] for c in h_lotus["craftable_now"]}
        self.assertNotIn("DA_InfinityEdge", miss_yes)
        self.assertNotIn("DA_JeweledGauntlet", miss_yes)
        self.assertNotIn("DA_InfinityEdge", craft_yes)
        self.assertNotIn("DA_JeweledGauntlet", craft_yes)
        self.assertTrue(h_lotus.get("lotus_replaced"))

        # Completed Anvil / Radiant Armory with Jeweled Lotus II penalizes & tags IE / JG as "暴击重叠"!
        mt = CompLibrary(self.catalog, "metatft")
        jinx_comp = next((c["id"] for c in mt.entries() if "金克丝" in c.get("name", "")), None)
        arm = compare_armory_choices(
            self.catalog,
            "completed",
            ["DA_InfinityEdge", "DA_JeweledGauntlet", "DA_DragonsClaw", "DA_SteadfastHeart"],
            jinx_comp,
            owned_augments=["DA_JeweledLotus_II"],
        )
        arm_by = {c["id"]: c for c in arm["choices"]}
        self.assertEqual(arm_by["DA_InfinityEdge"]["fit_tag"], "暴击重叠")
        self.assertEqual(arm_by["DA_JeweledGauntlet"]["fit_tag"], "暴击重叠")
        self.assertNotIn(arm["best"]["id"], ("DA_InfinityEdge", "DA_JeweledGauntlet"))

        # 3) Level 9 Low-HP pacing text should NOT tell an already-Level-9 player to give up pushing 9!
        p9 = pacing_advice("6-3", 9, 10, "速9", "", hp=25)
        self.assertIn("残血锁血(HP 25)", p9)
        self.assertIn("9 级", p9)
        self.assertNotIn("强冲 9", p9)

        # 4) Anvil row integer-step gap interpolation recovers a missing interior slot (slots 0, 1, 3 -> 4 boxes!)
        img = Image.new("RGB", (1920, 1080), (14, 18, 26))
        draw = ImageDraw.Draw(img)
        y0, sz, step = 870, 64, 230
        for idx in (0, 1, 3):  # Intentionally omit slot 2 to simulate weak/occluded interior icon border
            x0 = 580 + idx * step
            draw.rectangle([x0, y0, x0 + sz, y0 + sz], fill=(40, 70, 110), outline=(220, 210, 180), width=3)
        row = locate_anvil_icon_row(img)
        self.assertEqual(len(row), 4)
        xs = [box[0] for box, _ in row]
        self.assertAlmostEqual(xs[2], 580 + 2 * step, delta=6)

    def test_match12_pillar_combat_guard_and_gwen_salvage_slam_encouragement(self):
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.overlay_model import craftable_and_carousel, salvage_active_mode
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.visual_attributes import is_consumable

        # 1) DA_ScissorSalvager is classified as a consumable (like Reforger), not polluting completed-item counts
        self.assertTrue(is_consumable("DA_ScissorSalvager"))

        # 2) Away-board combat MUST NOT append opponent's unseen augment as a phantom 4th augment!
        dummy = QtApp.__new__(QtApp)
        dummy.owned_augments = ["DA_BodyguardTraining", "DA_RollingForDays", "DA_GlassCannon_Gold"]
        dummy._pillar_confirm_votes = {}
        dummy._user_removed_augments = set()
        dummy._recent_modal_choices = set()
        dummy._last_auto_aug_round = None
        dummy.state = type("S", (), {"augments": list(dummy.owned_augments)})()
        dummy._save_active_match_state = lambda: None
        dummy.last_direction_sig = "sig"
        # Simulate 3 frames of away-board combat seeing opponent's DA_19_RareCollection -> MUST BE IGNORED!
        for _ in range(3):
            dummy._sync_pillar_augments(["DA_19_RareCollection"], self.catalog, in_combat=True)
        self.assertEqual(len(dummy.owned_augments), 3)
        self.assertNotIn("DA_19_RareCollection", dummy.owned_augments)
        # Even in prep, standard pillar auto-sync caps at 3 augments unless confirmed in _recent_modal_choices!
        for _ in range(3):
            dummy._sync_pillar_augments(["DA_19_RareCollection"], self.catalog, in_combat=False)
        self.assertEqual(len(dummy.owned_augments), 3)

        # 3) Gwen Scissors encounter & Salvage Bin encourage slamming at >=2 components & lift "防手滑" caution!
        stab = BoardScanStabilizer()
        s1 = stab.stabilize({"stage": "1-1", "gwen_salvage_encounter": True, "traits": []}, now_ts=1.0)
        self.assertTrue(s1.get("gwen_salvage_encounter"))
        s2 = stab.stabilize({"stage": "2-2", "gwen_salvage_encounter": False, "traits": []}, now_ts=30.0)
        self.assertTrue(s2.get("gwen_salvage_encounter"))

        self.assertEqual(salvage_active_mode({"stage": "2-5", "gwen_salvage_encounter": True}), "gwen_encounter")
        self.assertIsNone(salvage_active_mode({"stage": "5-2", "gwen_salvage_encounter": True}))
        self.assertEqual(salvage_active_mode({"stage": "5-2", "has_salvager": True}), "gwen_scissor")
        self.assertEqual(salvage_active_mode({"stage": "5-2"}, owned_augments=["DA_SalvageBin"]), "salvage_bin")

        recipes = (self.catalog.pack.get("academy") or {}).get("recipes") or self.catalog.pack.get("recipes", {})
        def _mk(iid, nm):
            return {"id": iid, "name": nm, "components": [{"id": c, "name": self.catalog.name(c)} for c in (recipes.get(iid) or ())]}
        det = {
            "id": "synthetic_gwen_slam",
            "name": "测试格温打捞阵",
            "pace_badge": "速9",
            "gear": [
                {"primary": True, "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                 "summary": [_mk("DA_InfinityEdge", "无尽之刃"), _mk("DA_GiantSlayer", "巨人杀手")]},
                {"unit": {"id": "DA_Yorick19", "name": "约里克"},
                 "summary": [_mk("DA_WarmogsArmor", "狂徒铠甲")]},
            ],
        }
        # Only 2 components on bench (Vest + Cloak -> Gargoyle, not BiS): normally silent, with Gwen -> encourages slam!
        scan_2parts = {
            "stage": "2-2", "level": 4, "gold": 10, "hp": 100,
            "gwen_salvage_encounter": True,
            "inventory_components": {"DA_Component_ChainVest": 1, "DA_Component_NegatronCloak": 1},
            "equipped_items": [], "inventory_items": [],
        }
        h_gwen = craftable_and_carousel(scan_2parts, det, self.catalog)
        self.assertEqual(h_gwen.get("salvage_mode"), "gwen_encounter")
        self.assertIn("格温打捞术", h_gwen.get("tempo_slam_line") or "")
        self.assertIn("石像鬼石板甲", h_gwen.get("tempo_slam_line") or "")

        # With Salvage Bin + scarce carry component (1 Sword + 1 Belt -> Sterak's/Warmog's check): "防手滑" is lifted!
        det_caution = {
            "id": "synthetic_gwen_caution",
            "name": "测试解除防手滑",
            "pace_badge": "速9",
            "gear": [
                {"primary": True, "unit": {"id": "DA_Jinx19", "name": "金克丝"},
                 "summary": [_mk("DA_InfinityEdge", "无尽之刃")]},
                {"unit": {"id": "DA_Yorick19", "name": "约里克"},
                 "summary": [_mk("DA_SteraksGage", "斯特拉克的挑战护手")]},
            ],
        }
        scan_caution = {
            "stage": "2-5", "level": 5, "gold": 20, "hp": 92,
            "gwen_salvage_encounter": True,
            "inventory_components": {"DA_Component_BFSword": 1, "DA_Component_GiantsBelt": 1},
            "equipped_items": [], "inventory_items": [],
        }
        h_norm = craftable_and_carousel({**scan_caution, "gwen_salvage_encounter": False}, det_caution, self.catalog)
        self.assertIn("防手滑", h_norm.get("craft_caution_line") or "")
        h_free = craftable_and_carousel(scan_caution, det_caution, self.catalog)
        self.assertIsNone(h_free.get("craft_caution_line"))

    def test_match13_bard_unique_filter_trait_ocr_and_2star_jax_direction_boost(self):
        from tft_assistant.board_directions import recommend_directions
        from tft_assistant.board_scanner import _parse_trait
        from tft_assistant.overlay_model import pacing_advice
        from tft_assistant.visual_attributes import is_consumable

        # 1) Bard intrinsic passive icon must be filtered out as non-equipment
        self.assertTrue(is_consumable("DA_Bard19_UniqueItem"))

        # 2) _parse_trait cleans border artifacts, handles glued '12 经纪人', 1-char typos & count_hint
        t1 = _parse_trait("」独立音乐人", 0.94, self.catalog)
        self.assertEqual((t1["name"], t1["count"], t1["active"]), ("独立音乐人", 1, True))
        t2 = _parse_trait("12 经纪人", 0.92, self.catalog)
        self.assertEqual((t2["name"], t2["count"], t2["active"]), ("经纪人", 2, True))
        t3 = _parse_trait("。离子火花", 0.99, self.catalog, count_hint=9)
        self.assertEqual((t3["name"], t3["count"], t3["active"]), ("离子火花", 9, True))
        t4 = _parse_trait("非王流", 0.93, self.catalog)
        self.assertEqual((t4["name"], t4["count"]), ("非主流", 1))
        t5 = _parse_trait("心之钢", 0.70, self.catalog)
        self.assertEqual((t5["name"], t5["count"]), ("心之钢", 1))
        t6 = _parse_trait("法师1", 0.78, self.catalog)
        self.assertEqual((t6["name"], t6["count"]), ("法师", 1))

        # 3) Holding natural 2★ Jax at Stage 2-1 immediately pushes 护卫·贾克斯 into Top 1-2!
        scan_jax2 = {
            "stage": "2-1", "level": 3, "gold": 11,
            "traits": [
                {"id": "DA_Guardian19", "name": "护卫", "count": 2, "active": True},
                {"id": "DA_TrueDamage19", "name": "真实伤害", "count": 2, "active": False},
                {"id": "DA_Juggernaut19", "name": "主宰", "count": 1, "active": False},
                {"id": "DA_Prodigy19", "name": "天才", "count": 1, "active": False},
                {"id": "DA_EDM19", "name": "电子舞曲", "count": 1, "active": False},
                {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 1, "active": False},
            ],
            "unit_stars": {"DA_Jax19": 2},
            "inventory_components": {
                "DA_Component_GiantsBelt": 1,
                "DA_Component_TearOfTheGoddess": 1,
                "DA_Component_RecurveBow": 1,
            },
            "equipped_items": [], "inventory_items": [], "recap_units": [],
            "shop_units": ["DA_Katarina19", "DA_Zoe19", "DA_Lillia19", "DA_Kayn19", "DA_Ziggs19"],
        }
        rec = recommend_directions(scan_jax2, self.catalog, source="metatft", goal="win", limit=3)
        top_names = [c["name"] for c in rec["candidates"]]
        self.assertEqual(top_names[0], "护卫 · 贾克斯")
        self.assertTrue(any("二星主C 贾克斯" in r for r in rec["candidates"][0]["reasons"]))

        # 4) Level 7 reroll pacing displays "7级慢D", not stale "6级慢D"
        p7 = pacing_advice("4-6", 7, 36, "6级赌狗", "")
        self.assertIn("7级慢D", p7)
        self.assertNotIn("6级慢D", p7)

        # 5) Match 14 regressions:
        #    a) Dedicated count_hint ('3') overrides top-clipped digit ('2 迅击鼓手')
        t_ov = _parse_trait("2 迅击鼓手", 0.85, self.catalog, count_hint=3)
        self.assertEqual((t_ov["name"], t_ov["count"], t_ov["active"]), ("迅击鼓手", 3, True))
        t_alias = _parse_trait("2爵十乐", 0.74, self.catalog, count_hint=2)
        self.assertEqual((t_alias["name"], t_alias["count"], t_alias["active"]), ("爵士乐", 2, True))
        t_he = _parse_trait("合泰", 0.86, self.catalog)
        self.assertEqual((t_he["name"], t_he["count"]), ("合奏", 1))
        #    b) Pillar _base_family strips 'Prismatic' so DA_CheatCodePrismatic replaces hover_at_close mistake
        from tft_assistant.qt_ui.app import QtApp
        dummy = QtApp.__new__(QtApp)
        dummy.owned_augments = ["DA_KickStart"]
        dummy._pillar_confirm_votes = {}
        dummy._user_removed_augments = set()
        dummy._recent_modal_choices = {"DA_CheatCode", "DA_KickStart", "DA_Expedition"}
        dummy._last_auto_aug_round = {
            "picked": "DA_KickStart",
            "choices": ["DA_CheatCode", "DA_KickStart", "DA_Expedition"],
            "via": "hover_at_close",
        }
        dummy.state = type("S", (), {"augments": ["DA_KickStart"]})()
        dummy._save_active_match_state = lambda: None
        dummy.last_direction_sig = "sig"
        dummy._sync_pillar_augments(["DA_CheatCodePrismatic"], self.catalog, in_combat=False)
        dummy._sync_pillar_augments(["DA_CheatCodePrismatic"], self.catalog, in_combat=False)
        self.assertEqual(dummy.owned_augments, ["DA_CheatCodePrismatic"])
        #    c) Partial 2-unit recap tick must NOT wipe an 8-unit board snapshot in BoardScanStabilizer
        from tft_assistant.board_directions import BoardScanStabilizer
        stab = BoardScanStabilizer()
        full_recap = [{"id": u, "name": u, "stars": 2, "stars_known": True} for u in (
            "DA_Kayle19", "DA_Yorick19", "DA_Mel19", "DA_Locke19", "DA_Galio19", "DA_Bard19", "DA_Swain19", "DA_Olaf19"
        )]
        stab.stabilize({"stage": "5-1", "in_combat": False, "recap_units": full_recap, "traits": []}, now_ts=10.0)
        stab.stabilize({"stage": "5-2", "in_combat": False, "recap_units": full_recap[:2], "traits": []}, now_ts=20.0)
        self.assertEqual(len(stab._match_recap_units), 8)

    def test_stage1_to_3_inactive_2of3_level_gating_and_bought_bench_units(self):
        from tft_assistant.board_directions import recommend_directions
        from tft_assistant.overlay_model import _infer_board_ids
        from tft_assistant.s19_mechanics import infer_board_units_from_traits

        # 1) Grey inactive 3+ breakpoint trait (2/3 True Damage parsed as count=1) relaxes 1 -> 2 and recovers 3/3!
        m13_2_1_traits = [
            {"id": "DA_Bodyguard19", "name": "护卫", "count": 2, "active": True},
            {"id": "DA_TrueDamage19", "name": "真实伤害", "count": 1, "active": False},
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 1, "active": False},
            {"id": "DA_Prodigy19", "name": "天才", "count": 1, "active": False},
            {"id": "DA_EDM19", "name": "电子舞曲", "count": 1, "active": False},
            {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 1, "active": False},
        ]
        res_2_1 = infer_board_units_from_traits(m13_2_1_traits, level=3)
        self.assertEqual(res_2_1["mode"], "inactive_2of3")
        self.assertEqual(res_2_1["certain"], {"DA_Ekko19", "DA_Kennen19", "DA_Jax19"})

        # 2) Lv5 with full 9-row rail ('2+' overflow) must NOT hallucinate ununlocked Kobuko or unbought 4-cost Yorick/Locke!
        kayle_comp = next(c for c in self.catalog.pack.get("comps", []) if "凯尔" in c.get("name", "") and "迅击" in c.get("name", ""))
        kayle_pref = list(kayle_comp.get("units") or [])
        m14_2_5_traits = [
            {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 2, "active": True},
            {"id": "DA_Frontman19", "name": "主唱", "count": 2, "active": True},
            {"id": "DA_Heartsteel19", "name": "心之钢", "count": 1, "active": True},
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 1, "active": False},
            {"id": "DA_Arcanist19", "name": "法师", "count": 1, "active": False},
            {"id": "DA_Jazz19", "name": "爵士乐", "count": 1, "active": False},
            {"id": "DA_GlitterBomb19", "name": "高能流行", "count": 1, "active": False},
            {"id": "DA_Pentakill19", "name": "五杀乐队", "count": 1, "active": False},
            {"id": "DA_Collab19", "name": "合奏", "count": 1, "active": False},
        ]
        res_2_5 = infer_board_units_from_traits(
            m14_2_5_traits,
            level=5,
            preferred_units=kayle_pref,
            bought_units={"DA_Bard19", "DA_Olaf19", "DA_Ziggs19", "DA_Renekton19"},
        )
        self.assertNotIn("DA_Kobuko19", res_2_5["inferred"])
        self.assertNotIn("DA_Yorick19", res_2_5["inferred"])
        self.assertNotIn("DA_Locke19", res_2_5["inferred"])
        self.assertTrue({"DA_Ziggs19", "DA_Bard19", "DA_Olaf19", "DA_Renekton19"}.issubset(res_2_5["inferred"]))

        # 3) Lv6 full 9-row rail prefers low-cost real board (6/6) over unbought 4-cost Yorick/Locke exact hallucinations!
        m14_3_3_traits = [
            {"id": "DA_Jazz19", "name": "爵士乐", "count": 2, "active": True},
            {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 2, "active": True},
            {"id": "DA_Frontman19", "name": "主唱", "count": 2, "active": True},
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 2, "active": True},
            {"id": "DA_Heartsteel19", "name": "心之钢", "count": 1, "active": True},
            {"id": "DA_Illbeats19", "name": "大触打击乐", "count": 1, "active": False},
            {"id": "DA_Pentakill19", "name": "五杀乐队", "count": 1, "active": False},
            {"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 1, "active": False},
            {"id": "DA_IonicSpark19", "name": "离子火花", "count": 1, "active": False},
        ]
        res_3_3 = infer_board_units_from_traits(m14_3_3_traits, level=6, preferred_units=kayle_pref)
        self.assertEqual(
            res_3_3["certain"],
            {"DA_Galio19", "DA_Yunara19", "DA_Bard19", "DA_Sett19", "DA_Braum19", "DA_Olaf19"},
        )

        # 4) Stages 1-3 bought bench copies light up locked overlay portraits and boost direction scoring,
        #    while Stage 4+ reverts strictly to on-board units so sold early units do not linger.
        jax_comp = next(c for c in self.catalog.pack.get("comps", []) if "贾克斯" in c.get("name", "") and "护卫" in c.get("name", ""))
        scan_s2 = {
            "stage": "2-3", "level": 4, "gold": 12,
            "traits": m13_2_1_traits,
            "match_bought_counts": {"DA_Jax19": 2, "DA_Lillia19": 1, "DA_Nasus19": 1},
            "equipped_items": [], "inventory_items": [], "inventory_components": {}, "recap_units": [],
            "shop_units": [],
        }
        payload_s2 = build_overlay_payload(
            scan_s2,
            self.catalog,
            target_comp=jax_comp["id"],
            source="metatft",
        )
        owned_s2 = {u["id"] for u in payload_s2["roster"] if u.get("owned")}
        self.assertIn("DA_Jax19", owned_s2)
        self.assertIn("DA_Lillia19", owned_s2)
        self.assertIn("DA_Nasus19", owned_s2)

        scan_s4 = dict(scan_s2, stage="4-2", level=7)
        payload_s4 = build_overlay_payload(
            scan_s4,
            self.catalog,
            target_comp=jax_comp["id"],
            source="metatft",
        )
        owned_s4 = {u["id"] for u in payload_s4["roster"] if u.get("owned")}
        self.assertNotIn("DA_Lillia19", owned_s4)

        # 5) _track_match_shop_purchases records first buy into match_bought_counts while keeping stars_changed=False
        dummy = QtApp.__new__(QtApp)
        dummy.match_bought_counts = {}
        dummy.external_unit_copies = {}
        dummy.inferred_unit_stars = {}
        dummy._prev_match_shop = None
        dummy._prev_match_upgrade_slots = [False] * 5
        dummy._match_counted_slots = {}
        self.assertFalse(dummy._track_match_shop_purchases(["DA_Jax19", "DA_Kennen19", "DA_Lillia19", "DA_Sett19", "DA_Olaf19"]))
        self.assertFalse(dummy._track_match_shop_purchases([None, "DA_Kennen19", "DA_Lillia19", "DA_Sett19", "DA_Olaf19"]))
        self.assertEqual(dummy.match_bought_counts.get("DA_Jax19"), 1)
        # Bought bench units also feed into Stage 2 direction scoring via recommend_directions
        rec = recommend_directions(scan_s2, self.catalog, source="metatft", goal="win", limit=5)
        self.assertTrue(any("贾克斯" in c["name"] for c in rec["candidates"]))

    def test_deep_audit_5_fixes_hwnd_deferred_overflow_nodes_tooltip_level_and_shop_ocr(self):
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.board_scanner import _resolve_shop_champion
        from tft_assistant.s19_mechanics import infer_board_units_from_traits

        # 1) Shop OCR trailing digits & unique 1-char CJK substitution fallback
        self.assertEqual(self.catalog.name(_resolve_shop_champion("莉莉娅6", self.catalog)), "莉莉娅")
        self.assertEqual(self.catalog.name(_resolve_shop_champion("雷克顿95", self.catalog)), "雷克顿")
        self.assertEqual(self.catalog.name(_resolve_shop_champion("玛尔孔哈", self.catalog)), "玛尔扎哈")
        self.assertEqual(self.catalog.name(_resolve_shop_champion("贾壳斯", self.catalog)), "贾克斯")

        # 2) Match 12 3-7 Lv7 9-row + '2+' overflow no longer aborts at 2500 nodes
        m12_3_7_traits = [
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 4, "active": True},
            {"id": "DA_IonicSpark19", "name": "离子火花", "count": 4, "active": True},
            {"id": "DA_Frontman19", "name": "主唱", "count": 2, "active": True},
            {"id": "DA_Arcanist19", "name": "法师", "count": 2, "active": True},
            {"id": "DA_Illbeats19", "name": "大触打击乐", "count": 1, "active": False},
            {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 1, "active": False},
            {"id": "DA_Hitmaker19", "name": "音乐制作人", "count": 1, "active": False},
            {"id": "DA_Collab19", "name": "合奏", "count": 1, "active": False},
        ]
        res_m12 = infer_board_units_from_traits(m12_3_7_traits, level=7)
        self.assertEqual(res_m12["mode"], "overflow")
        self.assertGreater(res_m12["solutions"], 0)
        self.assertTrue({"DA_Jinx19", "DA_Annie19", "DA_Braum19"}.issubset(res_m12["certain"]))

        # 3) BoardScanStabilizer: monotonic level prevents Lv5 -> Lv1 popup drop,
        #    and item-hover tooltip occluding bottom grey traits preserves all 9 traits.
        stab = BoardScanStabilizer()
        full_traits = [
            {"id": "DA_Frontman19", "name": "主唱", "count": 3, "active": True},
            {"id": "DA_Pentakill19", "name": "五杀乐队", "count": 3, "active": True},
            {"id": "DA_Jazz19", "name": "爵士乐", "count": 2, "active": True},
            {"id": "DA_Swiftstriker19", "name": "迅击鼓手", "count": 2, "active": True},
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 2, "active": True},
            {"id": "DA_Heartsteel19", "name": "心之钢", "count": 1, "active": False},
            {"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 1, "active": False},
            {"id": "DA_OceanSong19", "name": "海之歌", "count": 1, "active": False},
            {"id": "DA_Collab19", "name": "合奏", "count": 1, "active": False},
        ]
        s1 = stab.stabilize({"stage": "4-1", "level": 7, "gold": 50, "hp": 70, "traits": full_traits}, now_ts=10.0)
        self.assertEqual(s1["level"], 7)
        self.assertEqual(len(s1["traits"]), 9)
        # Next frame: popup occludes level -> 1 and item-hover tooltip covers bottom 4 grey traits
        s2 = stab.stabilize({"stage": "4-1", "level": 1, "gold": 50, "hp": 70, "traits": full_traits[:5]}, now_ts=15.0)
        self.assertEqual(s2["level"], 7)
        self.assertEqual(len(s2["traits"]), 9)

        # 4) _handle_game_window_change defers reset instead of wiping mid-match state immediately
        dummy = QtApp.__new__(QtApp)
        dummy._last_game_hwnd = 1001
        dummy._pending_new_hwnd = False
        dummy.overlay_prefs = {"auto_new_match": True}
        dummy.state = type("S", (), {"target_comp": "some_comp"})()
        dummy.owned_augments = ["DA_CheatCodePrismatic"]
        dummy.last_board_scan = {"stage": "3-1", "level": 5}
        dummy._match_peak_stage = (3, 1)
        resets = []
        dummy._reset_match_progress = lambda reason="": resets.append(reason)
        dummy._handle_game_window_change(2002)
        self.assertEqual(resets, [])
        self.assertTrue(dummy._pending_new_hwnd)
        self.assertEqual(dummy._last_game_hwnd, 2002)

    def test_match15_kda_star_count_ap_ad_artifact_guard_remover_dedup_and_phantom_recap(self):
        from tft_assistant.artifacts import compare_artifact_choices
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.overlay_model import _infer_board_ids
        from tft_assistant.s19_mechanics import infer_board_units_from_traits

        # 1) S19 K/DA counts total star levels (a single 3★ Kai'Sa lights up '3 K/DA' for 3★/5★).
        m15_kda3_traits = [
            {"id": "DA_Illbeats19", "name": "大触打击乐", "count": 3, "active": True},
            {"id": "DA_Trickshot19", "name": "花式射手", "count": 3, "active": True},
            {"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 3, "active": True},
            {"id": "DA_KDA19", "name": "K/DA", "count": 3, "active": True},
            {"id": "DA_Frontman19", "name": "主唱", "count": 2, "active": True},
            {"id": "DA_Juggernaut19", "name": "主宰", "count": 2, "active": True},
            {"id": "DA_Arcanist19", "name": "法师", "count": 1, "active": False},
            {"id": "DA_Pentakill19", "name": "五杀乐队", "count": 1, "active": False},
            {"id": "DA_Collab19", "name": "合奏", "count": 1, "active": False},
        ]
        res_kda = infer_board_units_from_traits(m15_kda3_traits, level=7)
        self.assertEqual(res_kda["mode"], "kda_star")
        self.assertEqual(
            res_kda["certain"],
            {"DA_Braum19", "DA_Kaisa19", "DA_Olaf19", "DA_Vayne19", "DA_Illaoi19", "DA_Draven19", "DA_Swain19"},
        )

        # 2) AP-scaling Eternal Pact must NOT be pushed as #1 core item for pure AD carry Draven!
        draven = next(c for c in self.catalog.pack["comps"] if "德莱文" in c.get("name", "") and "花式" in c.get("name", ""))
        arm_res = compare_artifact_choices(
            self.catalog,
            ["DA_Artifact_HorizonFocus", "DA_Artifact_AegisOfDusk", "DA_Artifact_EternalPact", "DA_Artifact_ForbiddenIdol"],
            target_comp=draven["id"],
            scan={"equipped_items": ["DA_WarmogsArmor", "DA_InfinityEdge", "DA_GuinsoosRageblade"]},
        )
        ep = next(ch for ch in arm_res["choices"] if ch["id"] == "DA_Artifact_EternalPact")
        dusk = next(ch for ch in arm_res["choices"] if ch["id"] == "DA_Artifact_AegisOfDusk")
        self.assertNotEqual(ep.get("holder_id"), "DA_Draven19")
        self.assertGreater(dusk["score"], ep["score"])
        self.assertEqual(ep.get("fit_tag"), "与阵偏离")

        # 3) Magnetic Remover / selling a unit moves completed item to bench -> must NOT stay duplicated in equipped_items
        stab = BoardScanStabilizer()
        stab.stabilize({"stage": "6-4", "level": 7, "equipped_items": ["DA_Deathblade", "DA_InfinityEdge"], "inventory_items": [], "traits": []}, now_ts=10.0)
        s_rem = stab.stabilize({"stage": "6-5", "level": 7, "equipped_items": [], "inventory_items": ["DA_Deathblade", "DA_InfinityEdge"], "traits": []}, now_ts=15.0)
        self.assertEqual(s_rem.get("equipped_items"), [])
        s_re = stab.stabilize({"stage": "6-5", "level": 8, "equipped_items": ["DA_Deathblade", "DA_InfinityEdge"], "inventory_items": [], "traits": []}, now_ts=20.0)
        self.assertEqual(s_re.get("equipped_items").count("DA_Deathblade"), 1)

        # 4) Phantom recap unit (e.g. pinned-detail Aurora with trait Renegade absent from left rail) filtered on exact solve
        scan_phantom = {
            "stage": "2-5", "level": 5,
            "traits": [
                {"id": "DA_IonicSpark19", "name": "离子火花", "count": 3, "active": True},
                {"id": "DA_Frontman19", "name": "主唱", "count": 2, "active": True},
                {"id": "DA_Arcanist19", "name": "法师", "count": 2, "active": True},
                {"id": "DA_Mosher19", "name": "舞者", "count": 2, "active": True},
                {"id": "DA_Heartsteel19", "name": "心之钢", "count": 1, "active": True},
                {"id": "DA_Juggernaut19", "name": "主宰", "count": 1, "active": False},
                {"id": "DA_Collab19", "name": "合奏", "count": 1, "active": False},
                {"id": "DA_DemonVision19", "name": "摇滚恶魔", "count": 1, "active": False},
            ],
            "recap_units": [
                {"id": "DA_Aurora19", "name": "阿萝拉", "stars": None, "stars_known": False},
                {"id": "DA_Elise19", "name": "伊莉丝", "stars": None, "stars_known": False},
            ],
        }
        inferred_clean = _infer_board_ids(scan_phantom)
        self.assertNotIn("DA_Aurora19", inferred_clean)
        self.assertEqual(inferred_clean, {"DA_Elise19", "DA_Annie19", "DA_Briar19", "DA_Kayn19", "DA_Swain19"})

        # 5) Match 16 polish: 5-choice completed armory badge displays '成装五选一',
        #    and direct Augment -> Radiant Armory transition (prev_real_count == 0 -> CJK item labels) triggers scan!
        scan_c5 = {
            "stage": "6-1", "level": 7, "gold": 12,
            "traits": [], "equipped_items": [], "inventory_items": [], "inventory_components": {},
            "recap_units": [], "shop_units": [None] * 5,
            "armory_kind": "completed",
            "armory_choices": ["DA_Evenshroud", "DA_BlueBuff", "DA_AdaptiveHelm", "DA_RedBuff", "DA_Quicksilver"],
        }
        pl_c5 = build_overlay_payload(scan_c5, self.catalog, target_comp=draven["id"], source="metatft")
        self.assertIn("成装五选一", pl_c5.get("hud_badge") or "")

    def test_v131_augment_duplicator_forbids3star_hp_risk_random_craft_and_equipped_deduction(self):
        qiya = next(c for c in self.catalog.pack["comps"] if "奇亚娜" in c.get("name", "") and "非主流" in c.get("name", ""))
        jinx = next(c for c in self.catalog.pack["comps"] if "金克丝" in c.get("name", "") and "离子火花" in c.get("name", ""))

        # 1) Match 16 4-2: HeroicGrabBag++ (2 duplicators + 14g) decisively beats Staffsmith for Qiyana reroll!
        scan16 = {
            "stage": "4-2", "level": 6, "gold": 49, "hp": 62,
            "traits": [],
            "equipped_items": [
                "DA_EdgeOfNight", "DA_Radiant_HandOfJustice", "DA_Deathblade",
                "DA_GargoyleStoneplate", "DA_SpiritVisage", "DA_Evenshroud",
            ],
            "inventory_items": [], "inventory_components": {}, "recap_units": [], "shop_units": [],
        }
        r1 = compare_augments(
            self.catalog,
            ["DA_PlotArmor", "DA_Staffsmith", "DA_HeroicGrabBagPlusPlus"],
            stage="4-2",
            target=qiya["id"],
            scan=scan16,
            owned_augments=["DA_Renegade19_HighRolling", "DA_RadiantRelic"],
        )
        by_id1 = {c["id"]: c for c in r1["choices"]}
        self.assertEqual(r1["best"]["id"], "DA_HeroicGrabBagPlusPlus")
        self.assertGreater(by_id1["DA_HeroicGrabBagPlusPlus"]["score"], by_id1["DA_Staffsmith"]["score"] + 0.5)
        self.assertEqual(by_id1["DA_HeroicGrabBagPlusPlus"].get("fit_tag"), "极配阵容")

        # 2) DA_DuplicatorDeal (forbids 3-star) is heavily penalized for reroll comps and boosted for Fast 9!
        r_rr = compare_augments(self.catalog, ["DA_DuplicatorDeal", "DA_HeroicGrabBagPlusPlus"], stage="4-2", target=qiya["id"])
        dd_rr = next(c for c in r_rr["choices"] if c["id"] == "DA_DuplicatorDeal")
        self.assertEqual(dd_rr.get("fit_tag"), "与阵不搭")
        self.assertTrue(any("3 星" in msg or "3星" in msg for msg in dd_rr.get("reasons") or ()))

        r_f9 = compare_augments(self.catalog, ["DA_DuplicatorDeal", "DA_HeroicGrabBagPlusPlus"], stage="4-2", target=jinx["id"])
        dd_f9 = next(c for c in r_f9["choices"] if c["id"] == "DA_DuplicatorDeal")
        self.assertEqual(dd_f9.get("fit_tag"), "极配阵容")
        self.assertGreater(dd_f9["score"], dd_rr["score"] + 1.5)

        # 3) Low HP (HP=22): CursedCrown (2x player damage) is warned/penalized, while instant 16-reroll CommerceCore shines!
        r_low = compare_augments(
            self.catalog,
            ["DA_CursedCrown", "DA_CommerceCore", "DA_PlotArmor"],
            stage="4-2",
            target=qiya["id"],
            scan=dict(scan16, hp=22),
        )
        by_low = {c["id"]: c for c in r_low["choices"]}
        self.assertEqual(by_low["DA_CursedCrown"].get("fit_tag"), "与阵不搭")
        self.assertGreater(by_low["DA_CommerceCore"]["score"], by_low["DA_CursedCrown"]["score"] + 2.0)

        # 4) Untagged duo combat augment backfilled with 'combat', and Crown team-size detected on DA_Royalties
        self.assertIn("combat", _analyze_augment(self.catalog, "DA_19_HundredPercentChanceOfSlay")["tags"])
        self.assertTrue(_analyze_augment(self.catalog, "DA_Royalties")["is_team_size"])

    def test_v133_skydive_audit_fixes_lock_shop_augments_carousel_hp_and_popup(self):
        from tft_assistant.academy import augment_rating
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.board_scanner import _reconcile_augment_round_tiers
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import build_overlay_payload, craftable_and_carousel

        # 1) MetaTFT fallback in augment_rating + raw tierList fallback for all 361 rated augments
        r_duet2 = augment_rating(self.catalog, "DA_DangerousDuetII", "4-2")
        self.assertEqual(r_duet2.get("tier"), "B")
        self.assertEqual(r_duet2.get("provider"), "MetaTFT")
        r_bronze = augment_rating(self.catalog, "DA_BronzeForLifeII", "4-2")
        self.assertEqual(r_bronze.get("tier"), "S")
        cmp42 = compare_augments(
            self.catalog,
            ["DA_ItsMeBaby", "DA_ThatsThatEspresso", "DA_DangerousDuetII"],
            stage="4-2",
            owned_augments=["DA_Replication", "DA_CelestialBlessingIII"],
        )
        self.assertTrue(cmp42["fully_rated"])
        self.assertFalse(cmp42["action"].startswith("已评级选项中"))

        # 2) Roman-numeral sibling tier reconciliation fixes DA_DangerousDuetIII -> DA_DangerousDuetII in Gold 4-2 round
        raw_ch = {
            1: {"slot": 1, "raw": "是我，宝贝！", "confidence": 0.99, "id": "DA_ItsMeBaby", "name": "是我，宝贝！"},
            2: {"slot": 2, "raw": "浓缩咖啡", "confidence": 0.99, "id": "DA_ThatsThatEspresso", "name": "浓缩咖啡"},
            3: {"slot": 3, "raw": "奇异二重奏III", "confidence": 0.91, "id": "DA_DangerousDuetIII", "name": "奇异二重奏 III"},
        }
        _reconcile_augment_round_tiers(raw_ch, self.catalog)
        self.assertEqual(raw_ch[3]["id"], "DA_DangerousDuetII")

        # 3) Stage 4-1 carousel_components backfills to 3 unique components even when Carry+Tank deficit has only 1
        jax_comp = next(c for c in self.catalog.pack["comps"] if str(c.get("id")) == "431005")
        lib = CompLibrary(self.catalog, "metatft")
        jax_det = lib.details(str(jax_comp["id"]))
        scan41 = {
            "stage": "4-1", "level": 6, "gold": 50, "hp": 88,
            "traits": [
                {"id": "DA_Bodyguard19", "name": "护卫", "count": 4, "active": True},
                {"id": "DA_Heartsteel19", "name": "心之钢", "count": 1, "active": True},
                {"id": "DA_Soloist19", "name": "独立音乐人", "count": 1, "active": True},
            ],
            "equipped_items": [
                "DA_TitansResolve", "DA_TitansResolve", "DA_SpearOfShojin",
                "DA_HextechGunblade", "DA_Deathblade", "DA_DragonsClaw",
            ],
            "inventory_items": [
                "DA_Component_RecurveBow", "DA_Component_NeedlesslyLargeRod",
                "DA_Component_GiantsBelt", "DA_Component_TearOfTheGoddess",
            ],
            "inventory_components": {
                "DA_Component_RecurveBow": 1, "DA_Component_NeedlesslyLargeRod": 1,
                "DA_Component_GiantsBelt": 1, "DA_Component_TearOfTheGoddess": 1,
            },
            "shop_units": ["DA_Kayn19", "DA_Seraphine19_Indie", "DA_Elise19", "DA_Kayn19", "DA_KSante19"],
            "recap_units": [],
        }
        gh41 = craftable_and_carousel(scan41, jax_det, self.catalog)
        self.assertEqual(len(gh41["carousel_components"]), 3)
        self.assertEqual(len({c["id"] for c in gh41["carousel_components"]}), 3)

        # 4) Stage 2+ unlocked mode still generates shop_highlight_slots for #1 recommended comp
        scan32 = dict(scan41, stage="3-2", unit_stars={"DA_Jax19": 2, "DA_Nasus19": 2})
        pl32 = build_overlay_payload(scan32, self.catalog, source="metatft", goal="placement", target_comp=None)
        self.assertEqual(pl32["mode"], "comps")
        self.assertTrue(len(pl32.get("shop_highlight_slots") or []) >= 1)

        # 5) BoardScanStabilizer filters single-frame >25 HP OCR glitch (69 -> 30 -> 69) but accepts real 2-frame drop
        stab = BoardScanStabilizer()
        s1 = stab.stabilize({"stage": "5-4", "hp": 69, "traits": []}, now_ts=10.0)
        self.assertEqual(s1["hp"], 69)
        s_glitch = stab.stabilize({"stage": "5-5", "hp": 30, "traits": []}, now_ts=15.0)
        self.assertEqual(s_glitch["hp"], 69)
        s_recover = stab.stabilize({"stage": "5-5", "hp": 69, "traits": []}, now_ts=20.0)
        self.assertEqual(s_recover["hp"], 69)
        s_real1 = stab.stabilize({"stage": "5-6", "hp": 34, "traits": []}, now_ts=25.0)
        self.assertEqual(s_real1["hp"], 69)
        s_real2 = stab.stabilize({"stage": "5-6", "hp": 34, "traits": []}, now_ts=30.0)
        self.assertEqual(s_real2["hp"], 34)

        # 6) Offscreen Qt check: Top-3 card has one-click '锁' button & open non-pinned DetailPopup live-syncs
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QPushButton
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay
        app = QApplication.instance() or QApplication([])
        locked_ids = []
        ov = QtAdviceOverlay(
            on_close=lambda: None,
            on_lock_comp=lambda cid: locked_ids.append(cid),
            on_exclude_comp=lambda cid: None,
        )
        try:
            ov.update_structured(pl32, True, catalog=self.catalog)
            app.processEvents()
            btn_texts = [b.text() for b in ov.findChildren(QPushButton)]
            self.assertIn("锁", btn_texts)
            self.assertIn("避", btn_texts)
            # Simulate open non-pinned DetailPopup during a background payload update
            det0 = pl32["items"][0]["detail"]
            ov._active_detail = det0
            ov.detail_popup.show_for(None, ov, det0, self.catalog, pinned=False)
            self.assertTrue(ov.detail_popup.visible)
            pl32_updated = dict(pl32, signature=("updated-sig",), hud_badge="TDE 3-3")
            ov.update_structured(pl32_updated, True, catalog=self.catalog)
            app.processEvents()
            self.assertTrue(ov.detail_popup.visible)
        finally:
            ov.close_overlay()

    def test_v133_worn_component_craftable_and_post_craft_recognition(self):
        from tft_assistant.board_directions import BoardScanStabilizer, recommend_directions
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import craftable_and_carousel, flexible_item_slams

        jax_comp = next(c for c in self.catalog.pack["comps"] if str(c.get("id")) == "431005")
        lib = CompLibrary(self.catalog, "metatft")
        jax_det = lib.details(str(jax_comp["id"]))

        # 1) Champion wears 1 loose Recurve Bow + bench gets 1 Chain Vest -> immediately detects craftable Titan's Resolve!
        scan_worn = {
            "stage": "2-5", "level": 5, "gold": 20, "hp": 96,
            "traits": [{"id": "DA_Bodyguard19", "name": "护卫", "count": 2, "active": True}],
            "equipped_items": ["DA_Component_RecurveBow"],
            "bench_equipped_items": [],
            "inventory_items": ["DA_Component_ChainVest"],
            "inventory_components": {"DA_Component_ChainVest": 1},
            "shop_units": [], "recap_units": [],
        }
        gh = craftable_and_carousel(scan_worn, jax_det, self.catalog)
        craft_ids = {c["id"]: c for c in gh["craftable_now"]}
        self.assertIn("DA_TitansResolve", craft_ids)
        self.assertTrue(craft_ids["DA_TitansResolve"]["uses_worn"])
        self.assertIn("含棋子散件", craft_ids["DA_TitansResolve"]["recipe"])
        slams = flexible_item_slams(scan_worn, self.catalog, source="metatft", goal="win")
        self.assertTrue(any(s["id"] == "DA_TitansResolve" for s in slams))
        # Direction ranking also counts worn+bench craftable item
        rec = recommend_directions(scan_worn, self.catalog, source="metatft", goal="win", limit=5)
        self.assertTrue(any(c["id"] == str(jax_comp["id"]) for c in rec["candidates"]))

        # 2) Two loose components worn on units with EMPTY bench must NOT claim immediately craftable!
        scan_two_worn = dict(
            scan_worn,
            equipped_items=["DA_Component_RecurveBow", "DA_Component_ChainVest"],
            inventory_items=[],
            inventory_components={},
        )
        gh2 = craftable_and_carousel(scan_two_worn, jax_det, self.catalog)
        self.assertNotIn("DA_TitansResolve", {c["id"] for c in gh2["craftable_now"]})
        self.assertEqual(flexible_item_slams(scan_two_worn, self.catalog, source="metatft", goal="win"), [])

        # 3) After dragging Chain Vest onto the Bow-holder to craft Titan's Resolve, stabilizer credits Titan's
        #    and does NOT resurrect the consumed loose Bow from the prior frame!
        stab = BoardScanStabilizer()
        stab.stabilize(scan_worn, now_ts=10.0)
        scan_after = dict(
            scan_worn,
            equipped_items=["DA_TitansResolve"],
            inventory_items=[],
            inventory_components={},
        )
        out_after = stab.stabilize(scan_after, now_ts=15.0)
        self.assertIn("DA_TitansResolve", out_after["equipped_items"])
        self.assertNotIn("DA_Component_RecurveBow", out_after["equipped_items"])
        gh_after = craftable_and_carousel(out_after, jax_det, self.catalog)
        self.assertIn("DA_TitansResolve", gh_after["held_finished_counts"])

        # 4) Active-match two-step confirmation on overlay Reset button prevents accidental mid-game wipes
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay
        app = QApplication.instance() or QApplication([])
        reset_hits = []
        ov = QtAdviceOverlay(on_close=lambda: None, on_reset_initial=lambda: reset_hits.append(1))
        try:
            ov._last_payload = {"mode": "locked", "has_target": True}
            ov.reset_btn.click()
            self.assertEqual(len(reset_hits), 0)
            self.assertEqual(ov.reset_btn.text(), "确认重置?")
            ov.reset_btn.click()
            self.assertEqual(len(reset_hits), 1)
            self.assertEqual(ov.reset_btn.text(), "重置")
        finally:
            ov.close_overlay()

        # 5) capture.is_likely_game_window rejects browser/IDE tabs titled with '云顶之弈'/'TFT' and prefers real TFT client
        from tft_assistant.capture import Window, game_window_priority, is_likely_game_window
        browser_bili = Window(101, "自制开源免费云顶之弈决策助手 - 哔哩哔哩 - Google Chrome", 2560, 1392, class_name="Chrome_WidgetWin_1")
        ide_win = Window(102, "TFT_Decision_Engine - Antigravity", 2560, 1400, class_name="Chrome_WidgetWin_1")
        real_tft = Window(103, "TFT", 2560, 1369, class_name="RiotWindowClass")
        real_cn = Window(104, "云顶之弈", 2560, 1369, class_name="RiotWindowClass")
        self.assertFalse(is_likely_game_window(browser_bili))
        self.assertFalse(is_likely_game_window(ide_win))
        self.assertTrue(is_likely_game_window(real_tft))
        self.assertTrue(is_likely_game_window(real_cn))
        ordered = sorted([browser_bili, ide_win, real_tft], key=game_window_priority)
        self.assertEqual(ordered[0].handle, 103)

    def test_match4_thiefs_gloves_decay_unlock_idle_and_secondary_craft(self):
        from tft_assistant.board_directions import BoardScanStabilizer
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import build_overlay_payload, craftable_and_carousel

        # 1) BoardScanStabilizer: Reforged item & phantom 2nd duplicate decay cleanly after 2 clean prep stages,
        #    while combat VFX never evicts real equipped items!
        stab = BoardScanStabilizer(equipped_ttl=180.0)
        # Stage 4-1: Kraken's Fury + 2x Hand of Justice observed (one HOJ is a phantom duplicate)
        s1 = stab.stabilize({
            "stage": "4-1", "in_combat": False, "prep_confirmed": True,
            "equipped_items": ["DA_KrakensFury", "DA_HandOfJustice", "DA_HandOfJustice"],
            "inventory_items": [],
        }, now_ts=10.0)
        self.assertEqual(s1["equipped_items"].count("DA_KrakensFury"), 1)
        self.assertEqual(s1["equipped_items"].count("DA_HandOfJustice"), 2)

        # Stage 4-1 combat: VFX hides items -> stabilizer MUST preserve all items during combat!
        s_combat = stab.stabilize({
            "stage": "4-1", "in_combat": True,
            "equipped_items": [], "inventory_items": [],
        }, now_ts=20.0)
        self.assertIn("DA_KrakensFury", s_combat["equipped_items"])
        self.assertEqual(s_combat["equipped_items"].count("DA_HandOfJustice"), 2)

        # Stage 4-2 clean prep (Kraken's was reforged into Protector's Vow; only 1 real HOJ exists):
        # 1st unseen prep stage -> still tolerates 1-round occlusion
        s2 = stab.stabilize({
            "stage": "4-2", "in_combat": False, "prep_confirmed": True,
            "equipped_items": ["DA_ProtectorsVow", "DA_HandOfJustice"],
            "inventory_items": [],
        }, now_ts=50.0)
        self.assertIn("DA_ProtectorsVow", s2["equipped_items"])
        self.assertIn("DA_KrakensFury", s2["equipped_items"])

        # Stage 4-3 clean prep (2nd distinct prep stage without Kraken's or 2nd HOJ) -> evicted cleanly!
        s3 = stab.stabilize({
            "stage": "4-3", "in_combat": False, "prep_confirmed": True,
            "equipped_items": ["DA_ProtectorsVow", "DA_HandOfJustice"],
            "inventory_items": [],
        }, now_ts=90.0)
        self.assertIn("DA_ProtectorsVow", s3["equipped_items"])
        self.assertNotIn("DA_KrakensFury", s3["equipped_items"])
        self.assertEqual(s3["equipped_items"].count("DA_HandOfJustice"), 1)

        # 2) Locked card surfaces actionable unlock_line for Evelynn (and auto-clears once unlocked),
        #    idle_item_line for bench Thief's Gloves / Nashor's Tooth (ignoring Tactician's Crown & components),
        #    and secondary carry (副C 伊芙琳) craftable BiS!
        mt = CompLibrary(self.catalog, "metatft")
        qiyana_comp = next((c for c in mt.entries() if "奇亚娜" in c.get("name", "") and "非主流" in c.get("name", "")), None)
        self.assertIsNotNone(qiyana_comp)
        cid = str(qiyana_comp["id"])
        det = mt.details(cid)

        scan_locked = {
            "stage": "4-5", "level": 6, "gold": 50, "hp": 100,
            "traits": [],
            "equipped_items": ["DA_Deathblade", "DA_EdgeOfNight", "DA_HandOfJustice", "DA_GargoyleStoneplate", "DA_SpiritVisage", "DA_Evenshroud"],
            "inventory_items": [
                "DA_ThiefsGloves",
                "DA_NashorsTooth",
                "DA_TacticiansCrown",
                "DA_Component_NeedlesslyLargeRod",
                "DA_Component_SparringGloves",
            ],
            "inventory_components": {
                "DA_Component_NeedlesslyLargeRod": 1,
                "DA_Component_SparringGloves": 1,
            },
            "shop_units": [None] * 5,
            "recap_units": [],
            "unlocked_units": [],
        }
        payload = build_overlay_payload(scan_locked, self.catalog, target_comp=cid, library=mt)
        self.assertEqual(payload["mode"], "locked")
        # Unlock alert directly visible on main locked card before Evelynn is unlocked
        self.assertIn("伊芙琳", payload.get("unlock_line") or "")
        # Idle completed bench items surfaced (TG + Nashor's), while Tactician's Crown is excluded
        idle_line = payload.get("idle_item_line") or ""
        self.assertIn("窃贼手套", idle_line)
        self.assertIn("0装", idle_line)
        self.assertIn("纳什之牙", idle_line)
        self.assertNotIn("冠冕", idle_line)
        # Secondary carry Evelynn's Infinity Edge (Sword + Gloves) surfaced in craft_line
        gh = craftable_and_carousel(scan_locked, det, self.catalog)
        sec_crafts = [c for c in gh["craftable_now"] if c.get("role") == "副C"]
        self.assertTrue(sec_crafts, f"Expected 副C craftable item, got {gh['craftable_now']}")
        self.assertIn("给伊芙琳", payload.get("craft_line") or "")

        # Once Evelynn is unlocked, unlock_line automatically disappears!
        scan_unlocked = dict(scan_locked, unlocked_units=["DA_Evelynn19"])
        payload_u = build_overlay_payload(scan_unlocked, self.catalog, target_comp=cid, library=mt)
        self.assertNotIn("伊芙琳", payload_u.get("unlock_line") or "")

    def test_match5_pinata_dummy_belts_unlock_priority_and_lv10_pacing(self):
        from tft_assistant.comp_library import CompLibrary
        from tft_assistant.overlay_model import build_overlay_payload, craftable_and_carousel, pacing_advice

        mt = CompLibrary(self.catalog, "metatft")
        thresh_comp = next((c for c in mt.entries() if "锤石" in c.get("name", "") and "古典乐" in c.get("name", "")), None)
        self.assertIsNotNone(thresh_comp)
        cid = str(thresh_comp["id"])
        det = mt.details(cid)

        # 1) Pinata's 3 non-craftable Giant's Belts on the training dummy must NEVER trigger craftable_now!
        scan_pinata = {
            "stage": "4-1", "level": 8, "gold": 37, "hp": 77,
            "traits": [],
            "equipped_items": ["DA_Component_GiantsBelt", "DA_Component_GiantsBelt", "DA_Component_GiantsBelt"],
            "inventory_items": ["DA_Component_TearOfTheGoddess"],
            "inventory_components": {"DA_Component_TearOfTheGoddess": 1},
            "shop_units": [None] * 5, "recap_units": [], "unlocked_units": [],
            "owned_augments": ["DA_Pinata"],
        }
        gh = craftable_and_carousel(scan_pinata, det, self.catalog, owned_augments=["DA_Pinata"])
        self.assertEqual(gh["craftable_now"], [])

        # 2) At Stage 4-1 Lv8 on Classical Thresh, unlock_line MUST prioritize Thresh (main tank, anytime)
        #    and Vladimir (Lv8) rather than letting Lv9 Smeech crowd out Thresh!
        payload = build_overlay_payload(
            scan_pinata, self.catalog, target_comp=cid, library=mt, owned_augments=["DA_Pinata"],
        )
        ulk = payload.get("unlock_line") or ""
        self.assertIn("锤石", ulk)
        self.assertIn("弗拉基米尔", ulk)
        self.assertNotIn("史密奇", ulk)

        # 3) Level 10 pacing_advice must NEVER tell a Lv10 player to push to Level 10!
        p10 = pacing_advice("5-7", 10, 73, "速8", "古典乐·锤石", hp=51)
        self.assertIn("10级", p10)
        self.assertIn("D 干", p10)
        self.assertNotIn("冲 10", p10)


if __name__ == "__main__":
    unittest.main()
