"""Tests for 4-Lv/6-Lv transition hex boards, all-32 S19 unlock hints, and custom early board editor."""
from __future__ import annotations

import os
import unittest

from tft_assistant.comp_library import CompLibrary
from tft_assistant.custom_comps import normalize_custom_comp
from tft_assistant.data import DataStore
from tft_assistant.overlay_model import (
    build_comp_unlock_hints,
    build_overlay_payload,
    recommended_board_tab,
    resolve_early_board,
)
from tft_assistant.s19_mechanics import load_s19_mechanics


class EarlyTransitionAndUnlockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = DataStore().load()
        cls.mt = CompLibrary(cls.catalog, "metatft")
        cls.ac = CompLibrary(cls.catalog, "academy")
        cls.mech = load_s19_mechanics()

    def test_100_percent_early_and_mid_hex_board_coverage_across_all_comps(self):
        # Every single MetaTFT (68/68) and Academy (48/48) comp must produce valid 4-lv & 6-lv hex boards!
        for label, lib in (("metatft", self.mt), ("academy", self.ac)):
            for cid in lib.comps:
                det = lib.details(cid)
                eb = resolve_early_board(det, self.catalog)
                self.assertIsNotNone(eb, f"{label}:{cid} missing early_board")
                self.assertTrue(eb["early_cells"], f"{label}:{cid} missing early_cells")
                self.assertTrue(eb["mid_cells"], f"{label}:{cid} missing mid_cells")
                self.assertGreaterEqual(len(eb["mid_cells"]), len(eb["early_cells"]))
                self.assertTrue(eb["stage2_tip"])
                self.assertTrue(eb["stage3_tip"])
                # Verify all cell indices are unique and in 0..27
                for key in ("early_cells", "mid_cells"):
                    idxs = [c["board_index"] for c in eb[key]]
                    self.assertEqual(len(idxs), len(set(idxs)), f"{label}:{cid} duplicate hex in {key}")
                    self.assertTrue(all(0 <= i < 28 for i in idxs))

    def test_mid_board_always_fields_seraphine_and_stage3_final_low_cost_cores(self):
        c_mech = self.mech.get("champions") or {}
        for label, lib in (("metatft", self.mt), ("academy", self.ac)):
            for cid in lib.comps:
                det = lib.details(cid)
                eb = resolve_early_board(det, self.catalog)
                final_ids = [u["id"] for u in (det.get("units") or []) if u.get("id")]
                star_ids = [u["id"] for u in (det.get("three_star_targets") or []) if u.get("id")]
                mid_ids = [u["id"] for u in (eb.get("mid_units") or []) if u.get("id")]
                # Any comp containing Seraphine must field her in the Stage 3 (Level 6) mid-game board
                if "DA_Seraphine19_Indie" in final_ids:
                    self.assertIn(
                        "DA_Seraphine19_Indie",
                        mid_ids,
                        f"{label}:{cid} ({det.get('name')}) missing Seraphine in mid_units: {mid_ids}",
                    )
                # Every 1-3 cost Stage-3-available 3-star target must appear in mid_units (up to 6-slot capacity)
                eligible_stars = [
                    sid for sid in star_ids
                    if int((c_mech.get(sid) or {}).get("cost") or 1) <= 3
                    and not (((c_mech.get(sid) or {}).get("unlock") or {}).get("level_required") or 0) >= 7
                    and not (sid == "DA_Tibbers19" and "DA_Annie19" not in final_ids)
                    and not (sid == "DA_Kobuko19" and "DA_Ziggs19" not in final_ids)
                ]
                if len(eligible_stars) <= 6:
                    for sid in eligible_stars:
                        self.assertIn(
                            sid,
                            mid_ids,
                            f"{label}:{cid} ({det.get('name')}) missing 3-star core {sid} in mid_units: {mid_ids}",
                        )

    def test_unlock_hints_cover_non_seraphine_s19_unlocks(self):
        # Test a board containing Evelynn (no level gate), Kayle (Lv7), and Alistar (Lv7)
        units = [{"id": "DA_Evelynn19"}, {"id": "DA_Kayle19"}, {"id": "DA_Alistar19"}, {"id": "DA_Olaf19"}]
        hints = build_comp_unlock_hints(units, self.catalog, stage="2-2", carry_id="DA_Kayle19")
        names = [h["name"] for h in hints]
        self.assertIn("伊芙琳", names)
        self.assertIn("凯尔", names)
        self.assertIn("阿利斯塔", names)
        self.assertNotIn("奥拉夫", names)
        eve = next(h for h in hints if h["name"] == "伊芙琳")
        self.assertTrue(eve["urgent"])  # Stage 2 early unlock should be highlighted urgent
        kayle = next(h for h in hints if h["name"] == "凯尔")
        self.assertEqual(kayle["badge"], "7级解锁")

        # Mordekaiser as main carry must expose key retention caution (don't sell Gnar/early Pentakill!)
        morde_hints = build_comp_unlock_hints(
            [{"id": "DA_Mordekaiser19"}, {"id": "DA_Olaf19"}],
            self.catalog,
            stage="3-2",
            carry_id="DA_Mordekaiser19",
        )
        self.assertEqual(len(morde_hints), 1)
        m0 = morde_hints[0]
        self.assertTrue(m0["is_key"])
        self.assertTrue(m0["urgent"])
        self.assertIn("纳尔", m0["caution"])

    def test_stage_aware_default_board_tab_and_unlock_hints_in_overlay_payload(self):
        # Pick any MetaTFT comp containing at least one unlockable unit
        cid = next(iter(self.mt.comps))
        scan_s2 = {"stage": "2-2", "level": 4, "gold": 12, "recap_units": [], "traits": [], "shop": []}
        p2 = build_overlay_payload(scan_s2, self.catalog, target_comp=cid, library=self.mt)
        det2 = p2["detail"]
        self.assertEqual(det2["default_board_tab"], "early")
        self.assertIn("unlock_hints", det2)

        scan_s3 = {"stage": "3-2", "level": 6, "gold": 32, "recap_units": [], "traits": [], "shop": []}
        p3 = build_overlay_payload(scan_s3, self.catalog, target_comp=cid, library=self.mt)
        self.assertEqual(p3["detail"]["default_board_tab"], "mid")

        scan_s4 = {"stage": "4-2", "level": 8, "gold": 40, "recap_units": [], "traits": [], "shop": []}
        p4 = build_overlay_payload(scan_s4, self.catalog, target_comp=cid, library=self.mt)
        self.assertEqual(p4["detail"]["default_board_tab"], "final")

    def test_custom_comp_early_hex_board_and_editor_roundtrip(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.custom_comp_editor import QtCustomCompEditorDialog
        from tft_assistant.qt_ui.overlay import QtDetailPopup

        app = QApplication.instance() or QApplication([])
        draft = normalize_custom_comp({
            "name": "我的自建过渡测试",
            "position_units": [
                {"id": "DA_Mordekaiser19", "board_index": 3, "stars": 2, "items": ["DA_Bloodthirster"]},
                {"id": "DA_Kayle19", "board_index": 27, "stars": 2, "items": ["DA_GuinsoosRageblade"]},
            ],
            "early_units": [
                {"id": "DA_Olaf19", "board_index": 2, "stars": 2, "items": ["DA_Bloodthirster"]},
                {"id": "DA_Gnar19", "board_index": 21, "stars": 1, "items": []},
            ],
        }, catalog=self.catalog)
        self.assertEqual(len(draft["early_units"]), 2)
        self.assertEqual(draft["early_units"][0]["board_index"], 2)

        # Open editor, switch to early mode, add one more unit, switch back, and verify payload preserves both boards!
        dlg = QtCustomCompEditorDialog(self.catalog, comp_data=draft)
        dlg._switch_board_mode("early")
        self.assertEqual(len(dlg.board.cells), 2)
        dlg.board.place_champion("DA_Taric19", preferred_index=4)
        dlg._switch_board_mode("final")
        self.assertEqual(len(dlg.board.cells), 2)
        payload = dlg.build_payload()
        self.assertEqual(len(payload["position_units"]), 2)
        self.assertEqual(len(payload["early_units"]), 3)
        taric = next(u for u in payload["early_units"] if u["id"] == "DA_Taric19")
        self.assertEqual(taric["board_index"], 4)
        dlg.close()

        # Verify QtDetailPopup renders 3-tab early/mid/final + unlock hints without error!
        from tft_assistant.qt_ui.widgets import QtIconCache
        ic = QtIconCache()
        ic.sync(self.catalog)
        pop = QtDetailPopup(ic)
        scan_s2 = {"stage": "2-2", "level": 4, "gold": 14, "recap_units": [], "traits": [], "shop": []}
        ov = build_overlay_payload(scan_s2, self.catalog, target_comp=next(iter(self.mt.comps)), library=self.mt)
        pop._render_comp(ov["detail"])
        pop.close()
        app.processEvents()

    def test_unlocked_champions_hide_unlock_hints_automatically(self):
        # 431001 Pentakill Mordekaiser requires unlocking Mordekaiser
        scan_before = {"stage": "3-2", "level": 6, "gold": 30, "recap_units": [], "shop_units": [None] * 5}
        p_before = build_overlay_payload(scan_before, self.catalog, target_comp="431001", library=self.mt)
        ids_before = [h["id"] for h in p_before["detail"]["unlock_hints"]]
        self.assertIn("DA_Mordekaiser19", ids_before)

        # Once Mordekaiser appears in shop (or on board / persisted unlocked_units), its unlock hint disappears!
        scan_shop = {**scan_before, "shop_units": ["DA_Mordekaiser19", None, None, None, None]}
        p_shop = build_overlay_payload(scan_shop, self.catalog, target_comp="431001", library=self.mt)
        ids_shop = [h["id"] for h in p_shop["detail"]["unlock_hints"]]
        self.assertNotIn("DA_Mordekaiser19", ids_shop)

        scan_persisted = {**scan_before, "unlocked_units": ["DA_Mordekaiser19"]}
        p_pers = build_overlay_payload(scan_persisted, self.catalog, target_comp="431001", library=self.mt)
        ids_pers = [h["id"] for h in p_pers["detail"]["unlock_hints"]]
        self.assertNotIn("DA_Mordekaiser19", ids_pers)

    def test_100_percent_final_positioning_coverage_and_ionic_jinx_bridge(self):
        from tft_assistant.overlay_model import resolve_positioning

        # Every single MetaTFT and Academy comp must have a non-empty 1-to-1 final 4x7 positioning board!
        for lib in (self.mt, self.ac):
            for cid in lib.comps:
                det = lib.details(cid)
                mb = resolve_positioning(det, self.catalog)
                self.assertIsNotNone(mb, f"{lib.source}:{cid} ({det['name']}) missing final mini_board")
                self.assertGreaterEqual(len(mb["cells"]), min(len(det["units"]), 6))
                # Verify Ionic Spark Jinx (431025) bridges to its 8/9 match Ionic Spark Gwen/Jinx
                if cid == "431025":
                    self.assertEqual(det["related_academy"]["id"], "academy:set-19-ionic-spark")
                    self.assertEqual(len(mb["cells"]), len(det["units"]))

    def test_special_board_tokens_demon_idol_and_beach_pop_props(self):
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.overlay_model import resolve_positioning
        from tft_assistant.qt_ui.widgets import HexBoardWidget, QtIconCache

        # 1) Academy Draven Kai'Sa & MetaTFT 431022 (3 Rock Demon) both show Infernal Idol at exact Academy hex 17
        ac_pos = resolve_positioning(self.ac.details("academy:set-19-draven-kaisa"), self.catalog)
        ac_idol = next((c for c in ac_pos["cells"] if c.get("source_id") == "TFT19_Demonvision_InfernalIdol"), None)
        self.assertIsNotNone(ac_idol)
        self.assertEqual(ac_idol["board_index"], 17)
        self.assertEqual(ac_idol["name"], "恶魔偶像")

        mt_pos = resolve_positioning(self.mt.details("431022"), self.catalog)
        mt_idol = next((c for c in mt_pos["cells"] if c.get("source_id") == "TFT19_Demonvision_InfernalIdol"), None)
        self.assertIsNotNone(mt_idol)
        self.assertEqual(mt_idol["board_index"], 17)

        # 2) Pure 7 Rock Demon comp (431018) keeps Demon Idol but drops Ocean Song Maracas (ocean=0)
        mt_rock7 = resolve_positioning(self.mt.details("431018"), self.catalog)
        special_sids = {c.get("source_id") for c in mt_rock7["cells"] if c.get("is_special")}
        self.assertIn("TFT19_Demonvision_InfernalIdol", special_sids)
        self.assertNotIn("TFT19_Maracas", special_sids)

        # 3) Ocean Song comp (431006) keeps Maracas/Ukulele
        mt_ocean = resolve_positioning(self.mt.details("431006"), self.catalog)
        ocean_sids = {c.get("source_id") for c in mt_ocean["cells"] if c.get("is_special")}
        self.assertIn("TFT19_Maracas", ocean_sids)

        # 4) HexBoardWidget paints special tokens cleanly in Qt offscreen mode
        app = QApplication.instance() or QApplication([])
        ic = QtIconCache()
        ic.sync(self.catalog)
        w = HexBoardWidget(mt_pos["cells"], ic, height=160)
        w.resize(320, 160)
        pix = w.grab()
        self.assertFalse(pix.isNull())
        w.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
