"""Regression and unit tests for v1.4.0 dual-source item intelligence, emblems, toolbox UI, and CDN cache fix."""
import os
import unittest
from unittest.mock import patch

from tft_assistant.artifact_anvil import ArtifactAnvilRecognizer
from tft_assistant.artifacts import (
    artifact_comp_bonus,
    artifact_stats_table,
    best_artifacts_for_comp,
    compare_armory_choices,
    compare_artifact_choices,
    recommend_artifact_for_comp,
)
from tft_assistant.comp_library import CompLibrary
from tft_assistant.data import DataStore
from tft_assistant.item_intelligence import (
    best_comps_for_emblem,
    classify_artifact_power,
    craftable_stats_table,
    emblem_stats_table,
    evaluate_emblem_for_comp,
    radiant_stats_table,
)
from tft_assistant.overlay_model import build_overlay_payload
from tft_assistant.updater import fetch_latest_release_info


class ItemIntelligenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = DataStore().load()
        # The tracked offline S19 snapshot predates some v1.3.6 live sample rows. Add the
        # minimal empirical/academy entries these regression assertions exercise locally
        # (never touching production data/ files on disk).
        raw = cls.catalog.pack.setdefault("raw", {})
        mord = (raw.setdefault("unit_items", {}).setdefault("units", {})
                .setdefault("DA_Mordekaiser19", {"unit": "DA_Mordekaiser19", "count": 1, "avg": 4.36, "items": []}))
        if not any(isinstance(it, dict) and it.get("itemName") == "DA_Artifact_RapidFireCannon"
                   for it in (mord.get("items") or ())):
            mord.setdefault("items", []).append({"itemName": "DA_Artifact_RapidFireCannon"})
        item_tiers = cls.catalog.pack.setdefault("academy", {}).setdefault("item_tiers", {})
        item_tiers.setdefault("DA_GlitterBomb19_Emblem", {
            "tier": "C", "category": "emblems", "provider": "TFT Academy",
        })
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(cls.catalog)
        cls.lib = CompLibrary(cls.catalog, "metatft")

    def _find_comp_id(self, keyword: str) -> str:
        for cid, comp in self.lib.comps.items():
            if keyword in str(comp.get("name") or ""):
                return cid
        raise AssertionError(f"Comp containing {keyword!r} not found")

    def test_artifact_power_grades_separate_commit_strong_specialist_and_weak(self):
        tbl = artifact_stats_table(self.catalog)
        self.assertGreaterEqual(len(tbl), 32)

        # Fishbones & Forbidden Idol must be classified as weak (never commit/strong)
        fish = classify_artifact_power(self.catalog, "DA_Artifact_Fishbones")
        idol = classify_artifact_power(self.catalog, "DA_Artifact_ForbiddenIdol")
        self.assertEqual(fish["power_grade"], "weak")
        self.assertEqual(idol["power_grade"], "weak")
        self.assertEqual(fish["empirical_unit_ids"], [])

        # Wit's End is strong (顺手T1), NOT commit (定阵T0)
        wits = classify_artifact_power(self.catalog, "DA_Artifact_WitsEnd")
        self.assertEqual(wits["power_grade"], "strong")

        # Titanic Hydra & Blighting Jewel are commit (定阵T0)
        hydra = classify_artifact_power(self.catalog, "DA_Artifact_TitanicHydra")
        blight = classify_artifact_power(self.catalog, "DA_Artifact_BlightingJewel")
        self.assertEqual(hydra["power_grade"], "commit")
        self.assertEqual(blight["power_grade"], "commit")

        # Rapid Firecannon is specialist with empirical Mordekaiser proof
        rfc = classify_artifact_power(self.catalog, "DA_Artifact_RapidFireCannon")
        self.assertEqual(rfc["power_grade"], "specialist")
        self.assertIn("DA_Mordekaiser19", rfc["empirical_unit_ids"])

    def test_unlocked_artifact_armory_gates_commit_pivots_and_warns_weak(self):
        res = compare_artifact_choices(
            self.catalog,
            [
                "DA_Artifact_Fishbones",
                "DA_Artifact_WitsEnd",
                "DA_Artifact_BlightingJewel",
                "DA_Artifact_ForbiddenIdol",
            ],
        )
        choices = {c["id"]: c for c in res["choices"]}
        # Blighting Jewel (T0) must be #1 with commit pivot
        self.assertEqual(res["choices"][0]["id"], "DA_Artifact_BlightingJewel")
        self.assertEqual(choices["DA_Artifact_BlightingJewel"]["fit_tone"], "gold")
        self.assertIn("定阵直通", choices["DA_Artifact_BlightingJewel"]["summary"])

        # Wit's End (T1) clearly warns not to force-commit
        self.assertIn("不必强定阵", choices["DA_Artifact_WitsEnd"]["summary"])

        # Fishbones & Forbidden Idol must warn weak and return empty pivot_comps
        self.assertEqual(choices["DA_Artifact_Fishbones"]["fit_tone"], "warn")
        self.assertEqual(choices["DA_Artifact_Fishbones"]["pivot_comps"], [])
        self.assertIn("偏弱", choices["DA_Artifact_Fishbones"]["summary"])

    def test_locked_mordekaiser_and_draven_respect_strength_gate_and_specialist_spike(self):
        mord_cid = self._find_comp_id("莫德凯撒")
        draven_cid = self._find_comp_id("德莱文")

        # On Mordekaiser: RapidFireCannon gets empirical specialist boost & TitanicHydra wins, Fishbones is bottom & warn
        m_res = compare_artifact_choices(
            self.catalog,
            [
                "DA_Artifact_RapidFireCannon",
                "DA_Artifact_WitsEnd",
                "DA_Artifact_Fishbones",
                "DA_Artifact_TitanicHydra",
            ],
            target_comp=mord_cid,
        )
        m_by_id = {c["id"]: c for c in m_res["choices"]}
        self.assertEqual(m_res["choices"][0]["id"], "DA_Artifact_TitanicHydra")
        self.assertEqual(m_by_id["DA_Artifact_RapidFireCannon"]["fit_tag"], "特化适配")
        self.assertGreater(m_by_id["DA_Artifact_RapidFireCannon"]["score"], m_by_id["DA_Artifact_Fishbones"]["score"] + 1.0)
        self.assertEqual(m_by_id["DA_Artifact_Fishbones"]["fit_tone"], "warn")

        # On Draven: GoldCollector beats Fishbones decisively; Fishbones never labeled 绝配神器 and never gives direction bonus
        d_res = compare_artifact_choices(
            self.catalog,
            ["DA_Artifact_Fishbones", "DA_Artifact_GoldCollector"],
            target_comp=draven_cid,
        )
        self.assertEqual(d_res["choices"][0]["id"], "DA_Artifact_GoldCollector")
        d_fish = next(c for c in d_res["choices"] if c["id"] == "DA_Artifact_Fishbones")
        self.assertNotEqual(d_fish["fit_tag"], "绝配神器")
        self.assertEqual(d_fish["fit_tone"], "warn")

        d_det = self.lib.details(draven_cid)
        bonus, reasons = artifact_comp_bonus(self.catalog, ["DA_Artifact_Fishbones"], d_det)
        self.assertEqual(bonus, 0.0)
        self.assertEqual(reasons, [])
        top_arts = best_artifacts_for_comp(self.catalog, d_det, limit=6)
        self.assertNotIn("DA_Artifact_Fishbones", [a["id"] for a in top_arts])

        # RapidFireCannon synergy & AS overflow check works with canonical uppercase C
        ev_syn = recommend_artifact_for_comp(
            self.catalog,
            "DA_Artifact_RapidFireCannon",
            self.lib.details(mord_cid),
            held_items=["DA_GuinsoosRageblade", "DA_RedBuff"],
        )
        self.assertTrue(ev_syn.get("synergy_note"))
        self.assertTrue(ev_syn.get("conflict_note"))

    def test_radiant_and_craftable_real_data_tiers(self):
        rads = radiant_stats_table(self.catalog)
        self.assertGreaterEqual(len(rads), 35)
        self.assertEqual(rads["DA_SteraksGageRadiant"]["tier"], "S")
        self.assertEqual(rads["DA_CrownguardRadiant"]["tier"], "C")

        r_cmp = compare_armory_choices(
            self.catalog,
            "radiant",
            ["DA_CrownguardRadiant", "DA_SteraksGageRadiant", "DA_InfinityEdgeRadiant", "DA_QuicksilverRadiant"],
        )
        self.assertEqual(r_cmp["choices"][0]["id"], "DA_SteraksGageRadiant")
        self.assertEqual(r_cmp["choices"][-1]["id"], "DA_CrownguardRadiant")

        cr = craftable_stats_table(self.catalog)
        self.assertGreaterEqual(len(cr), 35)
        self.assertEqual(cr["DA_Quicksilver"]["tier"], "B")
        self.assertEqual(cr["DA_InfinityEdge"]["tier"], "S")
        self.assertLess(cr["DA_Quicksilver"]["sub_quality"], cr["DA_InfinityEdge"]["sub_quality"])

        draven_cid = self._find_comp_id("德莱文")
        c_cmp = compare_armory_choices(
            self.catalog,
            "completed",
            ["DA_Quicksilver", "DA_InfinityEdge", "DA_BrambleVest"],
            target_comp=draven_cid,
        )
        self.assertEqual(c_cmp["choices"][0]["id"], "DA_InfinityEdge")
        self.assertEqual(c_cmp["choices"][-1]["id"], "DA_Quicksilver")

    def test_emblem_intelligence_pivots_armory_and_overlay_payload(self):
        embs = emblem_stats_table(self.catalog)
        self.assertGreaterEqual(len(embs), 20)
        self.assertIn("DA_Mosher19_Emblem", embs)
        self.assertIn("DA_Bodyguard19_Emblem", embs)
        self.assertIsNotNone(embs["DA_Mosher19_Emblem"]["best_delta"])
        self.assertLess(embs["DA_Mosher19_Emblem"]["best_delta"], -0.4)

        pivots = best_comps_for_emblem(self.catalog, "DA_Bodyguard19_Emblem", limit=3)
        self.assertTrue(pivots)
        self.assertTrue(any("护卫" in p["name"] for p in pivots))

        # Dropping a low-cost unit for an emblem must NEVER break another active trait breakpoint
        # (e.g. Virtuoso Thresh + Bodyguard Emblem must NOT suggest dropping Nasus and losing 4 Virtuoso!)
        virtuoso_cid = self._find_comp_id("古典乐 · 锤石")
        ev_v = evaluate_emblem_for_comp(self.catalog, "DA_Bodyguard19_Emblem", self.lib.details(virtuoso_cid))
        self.assertNotEqual(ev_v.get("drop_unit_name"), "内瑟斯")
        self.assertNotIn("下低费内瑟斯", ev_v.get("summary") or "")

        # Smeech Lv9 printer survivorship bias must be auto-detected & corrected on Hitmaker / Mosher / GlitterBomb
        self.assertTrue(embs["DA_Hitmaker19_Emblem"]["survivorship_biased"])
        self.assertEqual(embs["DA_Hitmaker19_Emblem"]["tier"], "C")
        self.assertLess(embs["DA_Hitmaker19_Emblem"]["power_score"], 0.35)
        self.assertTrue(embs["DA_Mosher19_Emblem"]["survivorship_biased"])
        self.assertEqual(embs["DA_Mosher19_Emblem"]["tier"], "B")
        self.assertTrue(embs["DA_GlitterBomb19_Emblem"]["survivorship_biased"])

        # Emblem 4-choice armory recommender & overlay mode: S-tier Bodyguard beats Smeech-biased Mosher & weak Jazz
        e_cmp = compare_armory_choices(
            self.catalog,
            "emblem",
            ["DA_Mosher19_Emblem", "DA_Bodyguard19_Emblem", "DA_Jazz19_Emblem", "DA_Hitmaker19_Emblem"],
        )
        self.assertEqual(e_cmp["armory_kind"], "emblem")
        self.assertEqual(len(e_cmp["choices"]), 4)
        self.assertEqual(e_cmp["choices"][0]["id"], "DA_Bodyguard19_Emblem")
        self.assertEqual(e_cmp["choices"][-1]["id"], "DA_Hitmaker19_Emblem")

        payload = build_overlay_payload(
            {"stage": "3-2", "armory_kind": "emblem", "armory_choices": ["DA_Mosher19_Emblem", "DA_Bodyguard19_Emblem", "DA_Jazz19_Emblem"]},
            self.catalog,
        )
        self.assertEqual(payload["mode"], "artifacts")
        self.assertIn("纹章", payload["hud_badge"])
        self.assertEqual(len(payload["items"]), 3)

        # Recognizer builds emblem template bank cleanly
        rec = ArtifactAnvilRecognizer(self.catalog)
        self.assertIn("emblem", rec._banks)
        self.assertGreaterEqual(len(rec._banks["emblem"]["templates"]), 15)

    def test_s19_tools_offscreen_renders_upgraded_item_and_emblem_tabs(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.s19_tools import QtS19ToolsDialog

        app = QApplication.instance() or QApplication([])
        dlg = QtS19ToolsDialog(self.catalog, initial_tab="artifacts")
        try:
            dlg._set_artifact_mode("radiants")
            dlg._set_artifact_mode("craftables")
            dlg._set_artifact_mode("artifacts")
            dlg._switch_tab("emblems")
            self.assertGreater(dlg.emb_list_layout.count(), 5)
            self.assertGreater(dlg.emb_detail_layout.count(), 2)
        finally:
            dlg.close()
            app.processEvents()

    def test_updater_skips_stale_cdn_manifest_to_preserve_incremental_patch(self):
        gh_latest = {
            "tag_name": "v1.3.1",
            "name": "TDE v1.3.1",
            "body": "notes",
            "html_url": "https://github.com/Nekodake/TFT_Decision_Engine/releases/tag/v1.3.1",
            "assets": [
                {"name": "TDE_Win64_Portable.zip", "size": 150_000_000, "browser_download_url": "https://github.com/full.zip"},
                {"name": "TDE_Patch.zip", "size": 8_500_000, "browser_download_url": "https://github.com/patch.zip"},
            ],
        }
        stale_cdn = {
            "tag": "v1.3.0",
            "download_url": "https://github.com/old.zip",
            "patch": {"runtime_hash": "oldhash", "download_url": "https://github.com/old_patch.zip", "size": 8_000_000},
        }
        fresh_raw = {
            "tag": "v1.3.1",
            "download_url": "https://github.com/full.zip",
            "sha256": "a" * 64,
            "patch": {
                "runtime_hash": "f6e472ed31d59067",
                "sha256": "b" * 64,
                "size": 8_500_000,
                "download_url": "https://github.com/patch.zip",
            },
        }

        def fake_get(url, timeout=4.0):
            if "api.github.com" in url:
                return gh_latest
            if "stale-cdn" in url:
                return stale_cdn
            if "fresh-raw" in url:
                return fresh_raw
            return None

        with patch("tft_assistant.updater._http_get_json", side_effect=fake_get):
            info = fetch_latest_release_info(
                current_version="1.3.0",
                api_url="https://api.github.com/repos/x/y/releases/latest",
                manifest_urls=("https://stale-cdn/latest.json", "https://fresh-raw/latest.json"),
            )
        self.assertIsNotNone(info)
        self.assertEqual(info["tag"], "v1.3.1")
        self.assertEqual(info["sha256"], "a" * 64)
        self.assertEqual(info["patch"]["runtime_hash"], "f6e472ed31d59067")

    def test_overlay_atomic_swap_never_collapses_upward(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.overlay import QtAdviceOverlay

        app = QApplication.instance() or QApplication([])
        ov = QtAdviceOverlay(on_close=lambda: None)
        try:
            cid = self._find_comp_id("护卫 · 贾克斯")
            p1 = build_overlay_payload({"stage": "3-2", "level": 6, "gold": 25}, self.catalog, target_comp=cid)
            p2 = build_overlay_payload({"stage": "3-3", "level": 6, "gold": 32}, self.catalog, target_comp=cid)
            ov.update_structured(p1, True, catalog=self.catalog)
            app.processEvents()
            h1 = ov.height()
            self.assertGreater(h1, 200)
            old_container = ov.structured_container
            ov.update_structured(p2, True, catalog=self.catalog)
            h2_immediate = ov.height()
            app.processEvents()
            h2_settled = ov.height()
            # Container swapped atomically; immediate height must never collapse upward to header-only!
            self.assertIsNot(ov.structured_container, old_container)
            self.assertGreater(h2_immediate, 200)
            self.assertLessEqual(abs(h2_settled - h2_immediate), 24)
        finally:
            ov.close_overlay()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
