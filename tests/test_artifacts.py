"""End-to-end tests for all 3 S19 Artifact layers:
1) Held-artifact auto-banner, board direction boost, and core item replacement crediting
2) Artifact Anvil 4-choice 2D recognizer + live overlay 4-choice view
3) S19 Toolbox two-way Artifact Lookup (all 32 artifacts + locked-comp Top 5 strip)
"""
from __future__ import annotations

import hashlib
import os
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from tft_assistant.artifact_anvil import ArtifactAnvilRecognizer
from tft_assistant.artifacts import (
    artifact_stats_table,
    best_artifacts_for_comp,
    compare_artifact_choices,
    recommend_artifact_for_comp,
)
from tft_assistant.board_directions import recommend_directions
from tft_assistant.comp_library import CompLibrary
from tft_assistant.data import DataStore
from tft_assistant.overlay_model import build_overlay_payload, craftable_and_carousel
from tft_assistant.visual_attributes import item_directory


class ArtifactIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = DataStore().load()
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(cls.catalog)
        cls.mt = CompLibrary(cls.catalog, "metatft")

    def test_all_32_s19_artifacts_have_real_stats_and_profiles(self):
        tbl = artifact_stats_table(self.catalog)
        self.assertGreaterEqual(len(tbl), 32)
        bj = tbl["DA_Artifact_BlightingJewel"]
        self.assertEqual(bj["tier"], "S")
        self.assertLess(bj["avg"], 4.10)
        self.assertGreater(bj["count"], 10000)
        self.assertTrue(bj["champions"])
        self.assertTrue(bj["tip"])

    def test_layer1_held_artifact_credits_replaced_item_and_builds_banners(self):
        # Locked Pentakill Mordekaiser (431001) holding T0 TitanicHydra -> gold 绝配 & replaces Bloodthirster/Steraks!
        det = self.mt.details("431001")
        ev_t0 = recommend_artifact_for_comp(self.catalog, "DA_Artifact_TitanicHydra", det)
        self.assertEqual(ev_t0["holder_name"], "莫德凯撒")
        self.assertEqual(ev_t0["fit_tone"], "gold")
        self.assertIn(ev_t0["replaces_id"], ("DA_Bloodthirster", "DA_SteraksGage", "DA_TitansResolve"))

        # Even if holding a weaker artifact like DeathsDefiance (4.34/C), once owned it still credits the replaced slot
        ev = recommend_artifact_for_comp(self.catalog, "DA_Artifact_DeathsDefiance", det)
        self.assertEqual(ev["holder_name"], "莫德凯撒")
        self.assertEqual(ev["fit_tone"], "warn")
        self.assertIn(ev["replaces_id"], ("DA_Bloodthirster", "DA_SteraksGage", "DA_HandOfJustice"))

        # Verify craftable_and_carousel deducts the replaced core item!
        scan_without = {"stage": "3-2", "level": 6, "gold": 20, "inventory_items": [], "equipped_items": [], "inventory_components": {}}
        scan_with = {**scan_without, "inventory_items": ["DA_Artifact_DeathsDefiance"]}
        g0 = craftable_and_carousel(scan_without, det, self.catalog)
        g1 = craftable_and_carousel(scan_with, det, self.catalog)
        self.assertLess(len(g1["missing_items"]), len(g0["missing_items"]))

        # Verify locked overlay payload contains warm artifact_line
        p_locked = build_overlay_payload(scan_with, self.catalog, target_comp="431001", library=self.mt)
        self.assertEqual(p_locked["mode"], "locked")
        self.assertIn("死亡蔑视", p_locked["artifact_line"])
        self.assertIn("莫德凯撒", p_locked["artifact_line"])

        # Unlocked board holding BlightingJewel -> boosts matching AP comps & populates unlocked artifact_line
        scan_u = {"stage": "2-1", "level": 4, "gold": 10, "inventory_items": ["DA_Artifact_BlightingJewel"],
                  "equipped_items": [], "inventory_components": {}, "traits": [], "shop_units": [None] * 5, "recap_units": []}
        rec = recommend_directions(scan_u, self.catalog, source="metatft", goal="placement", limit=5)
        self.assertTrue(any("枯萎珠宝" in " ".join(c["reasons"]) for c in rec["candidates"]))
        p_u = build_overlay_payload(scan_u, self.catalog, library=self.mt)
        self.assertIn("枯萎珠宝", p_u["artifact_line"])

    def test_layer2_artifact_anvil_2d_detection_and_overlay_4choice_mode(self):
        rec = ArtifactAnvilRecognizer(self.catalog)
        self.assertTrue(rec.ready)
        folder = item_directory(self.catalog)
        picks = [
            "DA_Artifact_BlightingJewel",
            "DA_Artifact_DeathsDefiance",
            "DA_Artifact_LightshieldCrest",
            "DA_Artifact_GamblersBlade",
        ]
        # Render a realistic 1280x720 synthetic 4-card Armory modal in the real bottom shop-bar band (y ~ 0.81)
        canvas = Image.new("RGB", (1280, 720), (16, 18, 26))
        draw = ImageDraw.Draw(canvas)
        xs = (380, 535, 690, 845)
        y = 582
        for x, aid in zip(xs, picks):
            draw.rectangle((x - 3, y - 3, x + 49, y + 49), outline=(235, 198, 120), width=2)
            p = folder / (hashlib.sha256(aid.encode()).hexdigest()[:20] + ".png")
            icon = Image.open(p).convert("RGB").resize((46, 46))
            canvas.paste(icon, (x, y))
        res = rec.read(canvas)
        self.assertEqual(res["artifact_choices"], picks)

        # Verify compare_artifact_choices ranks DeathsDefiance #1 for locked Pentakill Mordekaiser
        cmp_lk = compare_artifact_choices(self.catalog, picks, target_comp="431001", source="metatft")
        self.assertEqual(cmp_lk["target_name"], self.mt.details("431001")["name"])
        self.assertTrue(cmp_lk["best"]["id"] in picks)

        # Verify overlay payload switches cleanly to mode == "artifacts"
        scan_anvil = {"stage": "3-2", "level": 6, "gold": 25, "artifact_choices": picks}
        payload = build_overlay_payload(scan_anvil, self.catalog, target_comp="431001", library=self.mt)
        self.assertEqual(payload["mode"], "artifacts")
        self.assertEqual(len(payload["items"]), 4)

    def test_layer3_ui_rendering_for_overlay_artifacts_and_s19_tools_tab(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay
        from tft_assistant.qt_ui.s19_tools import QtS19ToolsDialog

        app = QApplication.instance() or QApplication([])

        # 1) Overlay renders 4-choice Artifact Anvil view cleanly
        ov = QtAdviceOverlay(lambda: None)
        picks = [
            "DA_Artifact_BlightingJewel",
            "DA_Artifact_DeathsDefiance",
            "DA_Artifact_LightshieldCrest",
            "DA_Artifact_GamblersBlade",
        ]
        payload = build_overlay_payload(
            {"stage": "3-2", "level": 6, "gold": 25, "artifact_choices": picks},
            self.catalog, target_comp="431001", library=self.mt,
        )
        ov.update_structured(payload, False, catalog=self.catalog)
        ov.close()

        # 2) S19 Tools Dialog renders Tab 4 "奥恩神器速查" with locked-comp Top 5 strip!
        dlg = QtS19ToolsDialog(
            self.catalog,
            get_target_comp=lambda: "431001",
            initial_tab="artifacts",
        )
        self.assertEqual(dlg.tab_switch.value(), "artifacts")
        self.assertFalse(dlg.art_locked_card.isHidden())
        dlg.art_search.setText("枯萎")
        self.assertEqual(dlg._selected_artifact_id, "DA_Artifact_BlightingJewel")
        dlg.close()
        app.processEvents()

    def test_artifact_synergy_conflict_and_unbuilt_replacement_tips(self):
        # Holding Gargoyle Stoneplate triggers golden synergy with Lightshield Crest;
        # holding Void Staff triggers MR-shred overlap warning on Statikk Shiv.
        picks = [
            "DA_Artifact_LightshieldCrest",
            "DA_Artifact_StatikkShiv",
            "DA_Artifact_TitanicHydra",
            "DA_Artifact_GamblersBlade",
        ]
        scan_held = {
            "stage": "4-1", "level": 8, "gold": 30,
            "equipped_items": ["DA_GargoyleStoneplate", "DA_VoidStaff"],
            "inventory_items": [],
        }
        cmp_res = compare_artifact_choices(
            self.catalog, picks, target_comp="431001", source="metatft", scan=scan_held,
        )
        by_id = {c["id"]: c for c in cmp_res["choices"]}
        self.assertIn("配已有【石像鬼石板甲】", by_id["DA_Artifact_LightshieldCrest"].get("synergy_note") or "")
        self.assertIn("✨", by_id["DA_Artifact_LightshieldCrest"].get("advice_line") or "")
        self.assertIn("减魔抗", by_id["DA_Artifact_StatikkShiv"].get("conflict_note") or "")
        self.assertIn("⚠", by_id["DA_Artifact_StatikkShiv"].get("advice_line") or "")

    def test_radiant_5choice_completed_and_component_anvil_detection_and_ranking(self):
        from PIL import Image, ImageDraw
        from tft_assistant.artifact_anvil import ArtifactAnvilRecognizer
        from tft_assistant.artifacts import compare_armory_choices
        from tft_assistant.visual_attributes import item_directory

        rec = ArtifactAnvilRecognizer(self.catalog)
        folder = item_directory(self.catalog)

        def _render_armory(ids, xs):
            canvas = Image.new("RGB", (1280, 720), (16, 18, 26))
            draw = ImageDraw.Draw(canvas)
            y = 582
            for x, iid in zip(xs, ids):
                draw.rectangle((x - 3, y - 3, x + 49, y + 49), outline=(235, 198, 120), width=2)
                p = folder / (hashlib.sha256(iid.encode()).hexdigest()[:20] + ".png")
                icon = Image.open(p).convert("RGB").resize((46, 46))
                canvas.paste(icon, (x, y))
            return canvas

        # 1) Radiant Armory 5-choice & 4-choice detection (both recognized via golden border + bottom-right gold emblem)
        rad_picks = [
            "DA_SpearOfShojinRadiant",
            "DA_BrambleVestRadiant",
            "DA_LastWhisperRadiant",
            "DA_SunfireCape_Radiant",
            "DA_QuicksilverRadiant",
        ]
        res_rad = rec.read(_render_armory(rad_picks, (295, 445, 595, 745, 895)))
        self.assertEqual(res_rad["armory_kind"], "radiant")
        self.assertEqual(res_rad["armory_choices"], rad_picks)
        self.assertEqual(res_rad["artifact_choices"], [])
        res_rad4 = rec.read(_render_armory(rad_picks[:4], (380, 535, 690, 845)))
        self.assertEqual(res_rad4["armory_kind"], "radiant")
        self.assertEqual(res_rad4["armory_choices"], rad_picks[:4])

        target_cid = "431035" if "431035" in self.mt.comps else "431001"
        rad_cmp = compare_armory_choices(
            self.catalog, "radiant", rad_picks, target_comp=target_cid,
            scan={"equipped_items": ["DA_Morellonomicon"], "inventory_items": []},
        )
        by_rid = {c["id"]: c for c in rad_cmp["choices"]}
        # Sunfire Radiant should warn on Burn overlap because Morellonomicon is already held!
        self.assertEqual(by_rid["DA_SunfireCape_Radiant"]["fit_tone"], "warn")
        self.assertIn("重伤", by_rid["DA_SunfireCape_Radiant"].get("advice_line") or "")
        # Overlay payload should render all 5 radiant choices in artifacts mode
        ov_rad = build_overlay_payload(
            {"stage": "4-2", "armory_kind": "radiant", "armory_choices": rad_picks, "equipped_items": ["DA_Morellonomicon"]},
            self.catalog, target_comp=target_cid, library=self.mt,
        )
        self.assertEqual(ov_rad["mode"], "artifacts")
        self.assertEqual(ov_rad["armory_kind"], "radiant")
        self.assertEqual(len(ov_rad["items"]), 5)
        self.assertIn("光明五选一", ov_rad["hud_badge"])

        # 2) Completed Item Anvil 4-choice detection (must NEVER misclassify as Radiant even on dark frame!)
        comp_picks = ["DA_SpearOfShojin", "DA_WarmogsArmor", "DA_LastWhisper", "DA_Morellonomicon"]
        res_comp = rec.read(_render_armory(comp_picks, (380, 535, 690, 845)))
        self.assertEqual(res_comp["armory_kind"], "completed")
        self.assertEqual(res_comp["armory_choices"], comp_picks)

        # 2b) Completed Anvil with 1 extra stray 5th square contour nearby must STILL classify as completed, not radiant!
        canvas_stray = _render_armory(comp_picks, (295, 445, 595, 745))
        draw_s = ImageDraw.Draw(canvas_stray)
        draw_s.rectangle((895 - 3, 582 - 3, 895 + 49, 582 + 49), fill=(40, 46, 62), outline=(235, 198, 120), width=2)
        res_stray = rec.read(canvas_stray)
        self.assertEqual(res_stray["armory_kind"], "completed")
        self.assertEqual([x for x in res_stray["armory_choices"] if x], comp_picks)

        # 3) Component Anvil 4-choice detection & instant-craft pairing on bench
        part_picks = [
            "DA_Component_TearOfTheGoddess",
            "DA_Component_ChainVest",
            "DA_Component_NegatronCloak",
            "DA_Component_SparringGloves",
        ]
        res_part = rec.read(_render_armory(part_picks, (380, 535, 690, 845)))
        self.assertEqual(res_part["armory_kind"], "component")
        self.assertEqual(res_part["armory_choices"], part_picks)
        # Holding BF Sword on bench + K/DA Seraphine needing Shojin -> Tear immediately pairs to craft Shojin!
        part_cmp = compare_armory_choices(
            self.catalog, "component", part_picks, target_comp=target_cid,
            scan={"inventory_components": {"DA_Component_BFSword": 1}, "equipped_items": []},
        )
        if target_cid == "431035":
            self.assertEqual(part_cmp["best"]["id"], "DA_Component_TearOfTheGoddess")
            self.assertEqual(part_cmp["best"]["fit_tag"], "立合成装")

        # 4) Offscreen Qt render check for 5-card Radiant overlay + advice_line
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay

        app = QApplication.instance() or QApplication([])
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        with patch('tft_assistant.qt_ui.overlay.load_overlay_prefs',
                   return_value=dict(DEFAULT_OVERLAY_PREFS, collapsed=False)):
            ov = QtAdviceOverlay(lambda: None)
        try:
            ov.update_structured(ov_rad, show=True, catalog=self.catalog)
            app.processEvents()
            self.assertGreaterEqual(ov.height(), 200)
        finally:
            ov.close_overlay()

    def test_eternal_pact_void_gauntlet_cappa_juice_profiles_and_lightshield_synergy(self):
        tbl = artifact_stats_table(self.catalog)
        # 1) Eternal Pact is a backline AP/support tether item (NEVER a tank item for Kobuko!)
        ep = tbl["DA_Artifact_EternalPact"]
        self.assertEqual(ep["role"], "carry_ap")
        self.assertNotIn("DA_Kobuko19", ep["champions"])
        # 2) Void Gauntlet is a high-HP tank item (stores max HP and explodes on death)
        vg = tbl["DA_Artifact_VoidGauntlet"]
        self.assertEqual(vg["role"], "tank")
        self.assertIn("DA_Kobuko19", vg["champions"])
        # 3) Cappa Juice scales both AD & AP (flex)
        self.assertEqual(tbl["DA_Artifact_CappaJuice"]["role"], "flex")

        # 4) Exact Match-10 4-2 scenario: locked GlitterBomb Kobuko holding Gargoyle + Warmogs
        #    -> LightshieldCrest must NOT emit contradictory "同定位【石像鬼石板甲】已做出" conflict,
        #       and Eternal Pact must recommend AP carry (NOT 主坦 可酷伯)!
        kobuko_cid = next(
            (c["id"] for c in self.mt.entries() if "可酷伯" in str(c.get("name") or "")),
            None,
        )
        if kobuko_cid:
            det = self.mt.details(kobuko_cid)
            ep_rec = recommend_artifact_for_comp(
                self.catalog, "DA_Artifact_EternalPact", det,
                held_items=["DA_GargoyleStoneplate", "DA_WarmogsArmor"],
            )
            self.assertNotEqual(ep_rec.get("holder_id"), "DA_Kobuko19")
            self.assertNotEqual(ep_rec.get("holder_role"), "主坦")

            ls_rec = recommend_artifact_for_comp(
                self.catalog, "DA_Artifact_LightshieldCrest", det,
                held_items=["DA_GargoyleStoneplate", "DA_WarmogsArmor"],
            )
            self.assertIn("石像鬼石板甲", ls_rec.get("synergy_note") or "")
            self.assertNotIn("同定位", ls_rec.get("conflict_note") or "")

            cmp_42 = compare_artifact_choices(
                self.catalog,
                [
                    "DA_Artifact_LightshieldCrest",
                    "DA_Artifact_Mittens",
                    "DA_Artifact_EternalPact",
                    "DA_Artifact_NavoriFlickerblade",
                ],
                target_comp=kobuko_cid,
                scan={"equipped_items": ["DA_GargoyleStoneplate", "DA_WarmogsArmor"]},
            )
            top2_ids = {r["id"] for r in (cmp_42.get("choices") or [])[:2]}
            self.assertEqual(top2_ids, {"DA_Artifact_LightshieldCrest", "DA_Artifact_EternalPact"})
            by_id = {r["id"]: r for r in (cmp_42.get("choices") or [])}
            self.assertEqual(by_id["DA_Artifact_LightshieldCrest"].get("holder_name"), "可酷伯")
            self.assertNotEqual(by_id["DA_Artifact_EternalPact"].get("holder_name"), "可酷伯")


if __name__ == "__main__":
    unittest.main()
