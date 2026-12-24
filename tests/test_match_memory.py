"""Offline tests for the pure in-memory single-match memory module and its Jev integration."""
from __future__ import annotations

from copy import deepcopy
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tft_assistant import jev
from tft_assistant.data import DATA, DataStore
from tft_assistant.match_memory import ABANDON_REASONS, MatchMemory


def _snapshot_tree(root: Path):
    if not root.exists():
        return ("absent", ())
    entries = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, path.stat().st_size, digest))
    return ("present", tuple(entries))


def _answer(key="tempo", pick="c0", confidence=0.9):
    return {"answers": {key: {"type": "choice", "choice": pick, "confidence": confidence}}}


class MatchMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._data_tree_before = _snapshot_tree(DATA)
        cls._production_assets_before = _snapshot_tree(DATA / "assets")
        pointer = DATA / "current.json"
        cls._current_json_before = pointer.read_bytes() if pointer.is_file() else None
        cls._env_patch = patch.dict(os.environ, {"TDE_TW": "1", "QT_QPA_PLATFORM": "offscreen"})
        cls._env_patch.start()
        os.environ.pop("TDE_JEV", None)
        os.environ.pop("TDE_JEV_VISION", None)
        os.environ.pop("TYPESAFE_API_KEY", None)
        cls.catalog = DataStore().load()
        cls._old_assets_root = os.environ.get("TDE_ASSETS_ROOT")
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(cls.catalog)

    @classmethod
    def tearDownClass(cls):
        try:
            assert _snapshot_tree(DATA / "assets") == cls._production_assets_before
            assert _snapshot_tree(DATA) == cls._data_tree_before, "full data/ snapshot changed"
            pointer = DATA / "current.json"
            after = pointer.read_bytes() if pointer.is_file() else None
            assert after == cls._current_json_before
        finally:
            if cls._old_assets_root is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = cls._old_assets_root
            cls._env_patch.stop()

    def test_snapshot_recording_dedup_cap_and_compressed_summary(self):
        memory = MatchMemory(max_snapshots=3)
        token = memory.begin_match(now=0)
        self.assertEqual(token, (1, "tde-match-1"))
        self.assertTrue(memory.is_current(*token))

        self.assertTrue(memory.record_snapshot("1-1", hp=100, gold=0, level=1, streak=0, now=1))
        # Exact consecutive duplicates are ignored.
        self.assertFalse(memory.record_snapshot("1-1", hp=100, gold=0, level=1, streak=0, now=2))
        self.assertTrue(memory.record_snapshot("2-1", hp=94, gold=12, level=4, streak=0, now=3))
        self.assertTrue(memory.record_snapshot("2-2", hp=88, gold=20, level=4, streak=-1, now=4))
        self.assertTrue(memory.record_snapshot("2-3", hp=81, gold=31, level=5, streak=-2, now=5))
        self.assertTrue(memory.record_snapshot("2-5", hp=70, gold=44, level=5, streak=-3, now=6))
        exported = memory.export()
        self.assertLessEqual(len(exported["snapshots"]), 3)
        self.assertEqual([row["stage"] for row in exported["snapshots"]], ["2-2", "2-3", "2-5"])
        self.assertEqual(exported["snapshots"][-1]["seq"], 5)
        self.assertTrue(any(row["trend"] for row in exported["snapshots"]))

        summary = memory.summary(max_chars=200)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), 200)
        self.assertIn("2-5", summary)
        self.assertLessEqual(len(memory.summary(max_chars=80)), 80)
        tiny = memory.summary(max_chars=1)
        self.assertLessEqual(len(tiny), 1)
        self.assertEqual(memory.summary(max_chars=0), "")
        self.assertEqual(memory.snapshot(), memory.export())

    def test_augments_and_abandoned_comps_dedup_and_reasons(self):
        memory = MatchMemory()
        memory.begin_match()
        self.assertTrue(memory.record_augment("aug-1", name="海克斯A", stage="2-1"))
        self.assertFalse(memory.record_augment("aug-1", name="海克斯A", stage="2-1"))
        self.assertTrue(memory.record_augment("aug-2", name="海克斯B"))
        self.assertEqual(memory.export()["augments"][0]["id"], "aug-1")
        self.assertEqual(len(memory.export()["augments"]), 2)

        memory.sync_augments(["aug-2", "aug-3", "aug-2"], {"aug-3": "海克斯C"})
        exported = memory.export()
        self.assertEqual([row["id"] for row in exported["augments"]], ["aug-2", "aug-3"])
        self.assertEqual(exported["augments"][1]["name"], "海克斯C")
        self.assertTrue(memory.remove_augment("aug-2"))
        self.assertFalse(memory.remove_augment("aug-2"))

        self.assertTrue(memory.set_core_comp("comp-a", name="阵容A", stage="2-1"))
        self.assertFalse(memory.set_core_comp("comp-a", name="阵容A改", stage="2-2"))
        self.assertTrue(memory.set_core_comp("comp-b", name="阵容B", stage="3-1"))
        abandoned = memory.export()["abandoned_comps"]
        self.assertEqual(len(abandoned), 1)
        self.assertEqual(abandoned[0]["comp"], "comp-a")
        self.assertEqual(abandoned[0]["reason"], "切换核心阵容")

        self.assertTrue(memory.abandon_comp("comp-c", "玩家排除同行", name="阵容C", stage="3-2"))
        self.assertFalse(memory.abandon_comp("comp-c", "玩家排除同行", name="阵容C", stage="3-2"))
        self.assertFalse(memory.abandon_comp("comp-c", "同行太多SECRET", name="阵容C", stage="3-3"))
        rows = [row for row in memory.export()["abandoned_comps"] if row["comp"] == "comp-c"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "原因未知")
        self.assertTrue(memory.reinstate_comp("comp-c"))
        self.assertFalse(memory.reinstate_comp("comp-c"))

        self.assertTrue(memory.clear_core_comp(reason="解除锁阵", stage="4-1"))
        self.assertIsNone(memory.export()["core_comp"])
        row_b = [row for row in memory.export()["abandoned_comps"] if row["comp"] == "comp-b"][0]
        self.assertEqual(row_b["reason"], "解除锁阵")
        summary = memory.summary(max_chars=400)
        self.assertLessEqual(len(summary), 400)
        self.assertIn("abandoned=", summary)
        jev_summary = memory.jev_summary()
        self.assertEqual(set(jev_summary), {"generation", "augments", "abandoned_comps"})

    def test_generation_match_id_and_late_async_response_rejection(self):
        memory = MatchMemory()
        first_token = memory.begin_match()
        memory.record_snapshot("4-1", hp=50, gold=30, level=8)
        old_gen, old_id = memory.token()
        self.assertTrue(memory.is_current(old_gen, old_id))
        self.assertTrue(memory.is_current(generation=old_gen))
        self.assertTrue(memory.is_current(match_id=old_id))
        self.assertTrue(memory.token_is_current((old_gen, old_id)))

        new_token = memory.reset()
        self.assertEqual(new_token[0], first_token[0] + 1)
        self.assertNotEqual(new_token[1], old_id)
        # A late callback that captured the old token must be rejected after reset.
        self.assertFalse(memory.is_current(old_gen, old_id))
        self.assertFalse(memory.is_current(generation=old_gen))
        self.assertFalse(memory.is_current(match_id=old_id))
        self.assertFalse(memory.token_is_current((old_gen, old_id)))
        self.assertFalse(memory.token_is_current(("bad",)))
        self.assertTrue(memory.is_current(*new_token))
        self.assertEqual(memory.export()["snapshots"], [])

        with self.assertRaises(ValueError):
            memory.is_current()

        custom = memory.begin_match("custom-match-id")
        self.assertEqual(custom, (new_token[0] + 1, "custom-match-id"))
        self.assertTrue(memory.is_current(match_id="custom-match-id"))
        ended = memory.end_match()
        self.assertEqual(ended[0], custom[0] + 1)
        self.assertFalse(memory.is_current(match_id="custom-match-id"))

        # Invalidate rejects old tokens but preserves same-match memory data.
        memory.begin_match()
        memory.record_snapshot("2-1", hp=90, gold=10, level=4, now=1)
        old_token = memory.token()
        old_version = memory.version()
        memory.invalidate()
        self.assertFalse(memory.token_is_current(old_token))
        self.assertNotEqual(memory.version(), old_version)
        self.assertEqual(len(memory.export()["snapshots"]), 1)

        # Concurrent writers remain bounded and consistently sequenced.
        memory.begin_match()
        def writer(offset):
            for i in range(25):
                memory.record_snapshot(f"2-{offset + 1}", hp=50 - i, gold=i, level=4, now=i)
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        seqs = [row["seq"] for row in memory.export()["snapshots"]]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_jev_whitelist_summary_payload_and_mocked_request(self):
        memory = MatchMemory()
        memory.begin_match()
        comp_id = self.catalog.pack["comps"][0]["id"]
        other_id = self.catalog.pack["comps"][1]["id"]
        aug_id = next(iter(self.catalog.entities["augments"]))
        memory.record_snapshot("4-2", hp=50, gold=42, level=8, streak=-1, now=1)
        memory.record_augment(aug_id, name="商業頭腦", stage="2-1")
        memory.set_core_comp(comp_id, name="核心陣容A", stage="3-1")
        memory.abandon_comp(other_id, "玩家排除同行", name="備選陣容B", stage="3-2")
        memory.record_snapshot("4-3", hp=44, gold=47, level=8, now=2)

        scan = dict(stage="4-2", level=8, gold=42, hp=50, chat="SECRET_CHAT", image="SECRET_IMAGE",
                    match="SECRET_ACCOUNT", log_raw="SECRET_LOG")
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1", "TYPESAFE_API_KEY": "test"}):
            body, _labels = jev.plan(scan, {"mode": "locked"}, self.catalog, [aug_id],
                                     "placement", None, match_memory=memory)
        state = body["state"]
        self.assertIn("match_memory", state)
        self.assertLessEqual(set(state) - jev.JEV_STATE_ALLOWLIST, set())
        memory_state = state["match_memory"]
        self.assertLessEqual(set(memory_state) - jev.JEV_MEMORY_ALLOWLIST, set())
        for row in memory_state.get("abandoned_comps", []):
            self.assertLessEqual(set(row) - jev.JEV_MEMORY_ABANDONED_ALLOWLIST, set())
        for row in memory_state.get("recent", []):
            self.assertLessEqual(set(row) - jev.JEV_MEMORY_RECENT_ALLOWLIST, set())
        serialized = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("SECRET", serialized)
        self.assertNotIn("核心陣容A", serialized)
        self.assertNotIn("商業頭腦", serialized)
        self.assertNotIn("assets", body)
        self.assertLessEqual(len(json.dumps(memory_state, ensure_ascii=False)), jev.JEV_MEMORY_MAX_CHARS)
        self.assertEqual(memory_state["generation"], memory.generation)
        self.assertEqual(memory_state["core_comp"], comp_id)
        self.assertEqual(memory_state["augments"], [aug_id])

        # Extra/forged fields, nested objects, custom names and unknown values are dropped.
        forged = {
            "generation": 2, "core_comp": {"name": "SECRET_DICT"},
            "screenshot": "SECRET", "augments": [{"id": aug_id}, "dup", "dup", "custom:secret"],
            "abandoned_comps": [{"comp": other_id, "reason": "SECRET_REASON", "account": "SECRET"},
                                {"comp": "custom:private", "reason": "玩家排除同行"},
                                "not-a-dict"],
            "recent": [{"stage": {"x": "SECRET"}, "hp": 50},
                       {"stage": "4-2", "hp": {"v": 50}, "gold": True, "level": 8,
                        "streak": -1, "trend": "SECRET", "log_raw": "SECRET"}],
            "logs": "SECRET",
        }
        clean = jev.sanitize_match_memory(forged, self.catalog)
        self.assertIsNotNone(clean)
        self.assertLessEqual(set(clean) - jev.JEV_MEMORY_ALLOWLIST, set())
        serialized_clean = json.dumps(clean, ensure_ascii=False)
        self.assertNotIn("SECRET", serialized_clean)
        self.assertNotIn("custom:private", serialized_clean)
        self.assertEqual(clean["abandoned_comps"], [{"comp": other_id, "reason": "原因未知"}])
        self.assertLessEqual(len(serialized_clean), jev.JEV_MEMORY_MAX_CHARS)
        self.assertEqual(clean["recent"], [{"stage": "4-2", "level": 8, "streak": -1}])

        # Without memory the field is absent, and with Jev off configured() stays None.
        with patch.dict(os.environ, {"TDE_TW": "1"}):
            os.environ.pop("TDE_JEV", None)
            os.environ.pop("TYPESAFE_API_KEY", None)
            self.assertIsNone(jev.Advisor.configured())
            no_memory, _ = jev.plan(scan, {"mode": "locked"}, self.catalog, [aug_id],
                                    "placement", None)
            self.assertNotIn("match_memory", no_memory["state"])
            self.assertLessEqual(set(no_memory["state"]) - jev.JEV_STATE_ALLOWLIST, set())
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1", "TYPESAFE_API_KEY": "test"}):
            self.assertIsNotNone(jev.Advisor.configured())

        # Mocked Advisor send: the dispatched body includes the bounded memory field, no network.
        calls = []
        def send(body):
            calls.append(body)
            return _answer()
        with patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args))):
            advisor = jev.Advisor(send)
            advisor.advise(scan, {"mode": "locked"}, self.catalog, [aug_id],
                           "placement", None, now=0, match_memory=memory)
        self.assertEqual(len(calls), 1)
        self.assertIn("match_memory", calls[0]["state"])
        self.assertNotIn("SECRET", json.dumps(calls[0], ensure_ascii=False))

        calls_plain = []
        with patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args))):
            advisor_plain = jev.Advisor(lambda body: calls_plain.append(body) or _answer())
            advisor_plain.advise(scan, {"mode": "locked"}, self.catalog, [aug_id],
                                 "placement", None, now=0)
        self.assertEqual(len(calls_plain), 1)
        self.assertNotIn("match_memory", calls_plain[0]["state"])

    def test_app_sync_helper_only_runs_with_match_memory_and_respects_resets(self):
        from tft_assistant.qt_ui.app import QtApp

        with patch.dict(os.environ, {"TDE_JEV": "1"}):
            dummy_disabled = SimpleNamespace(match_memory=None, jev=object(), owned_augments=["DA_CommerceCore"],
                                             state=SimpleNamespace(target_comp=None),
                                             excluded_comps={"comp-a"})
            self.assertIsNone(QtApp._sync_jev_memory(dummy_disabled, self.catalog, {"stage": "4-2"}))

            comps = self.catalog.pack["comps"]
            self.assertGreaterEqual(len(comps), 2)
            first, second = comps[0]["id"], comps[1]["id"]
            aug_id = next(iter(self.catalog.entities["augments"]))
            memory = MatchMemory()
            memory.begin_match()
            dummy = SimpleNamespace(match_memory=memory, jev=object(), owned_augments=[aug_id],
                                    state=SimpleNamespace(target_comp=first),
                                    excluded_comps={second})
            scan = {"stage": "4-2", "hp": 50, "gold": 42, "level": 8}
            # Jev disabled/off or blocked must not update the memory.
            dummy_disabled.jev = None
            QtApp._sync_jev_memory(dummy_disabled, self.catalog, scan)
            dummy.jev = SimpleNamespace(blocked=True)
            QtApp._sync_jev_memory(dummy, self.catalog, scan)
            self.assertEqual(memory.export()["snapshots"], [])
            with patch.dict(os.environ, {"TDE_JEV": "0"}):
                dummy.jev = object()
                QtApp._sync_jev_memory(dummy, self.catalog, scan)
                self.assertEqual(memory.export()["snapshots"], [])
            dummy.jev = object()
            QtApp._sync_jev_memory(dummy, self.catalog, scan)
            memory.record_snapshot(**scan)
            QtApp._sync_jev_memory(dummy, self.catalog, scan)
        exported = memory.export()
        self.assertEqual(len(exported["snapshots"]), 1)
        self.assertEqual([row["id"] for row in exported["augments"]], [aug_id])
        self.assertEqual(exported["core_comp"]["id"], first)
        abandoned = {row["comp"]: row["reason"] for row in exported["abandoned_comps"]}
        self.assertEqual(abandoned.get(second), "玩家排除同行")

        # Switching target abandons the old core comp; reset invalidates the old token.
        old_token = memory.token()
        dummy.state.target_comp = second
        dummy.excluded_comps = set()
        with patch.dict(os.environ, {"TDE_JEV": "1"}):
            QtApp._sync_jev_memory(dummy, self.catalog, {"stage": "4-3", "hp": 44, "gold": 47, "level": 8})
        abandoned = {row["comp"]: row["reason"] for row in memory.export()["abandoned_comps"]}
        self.assertEqual(abandoned.get(first), "切换锁阵目标")
        memory.begin_match()
        self.assertFalse(memory.is_current(*old_token))
        self.assertEqual(memory.export()["snapshots"], [])

    def test_outbound_wire_body_drops_custom_names_and_nested_objects(self):
        comp_id = self.catalog.pack["comps"][0]["id"]
        other_id = self.catalog.pack["comps"][1]["id"]
        aug_id = next(iter(self.catalog.entities["augments"]))
        champion_ids = list(self.catalog.entities["champions"])
        trait_ids = list(self.catalog.entities["traits"])
        item_ids = list(self.catalog.entities["items"])

        memory = MatchMemory()
        memory.begin_match()
        memory.record_snapshot("4-2", hp=50, gold=42, level=8, trend="SECRET_TREND", now=1)
        memory.record_snapshot("2-1", hp=90, gold=10, level=4, trend={"x": "SECRET"}, now=2)
        memory.record_augment(aug_id, name="私密海克斯SECRET", stage="2-1")
        memory.set_core_comp(comp_id, name="私密核心阵容SECRET", stage="2-1")
        memory.abandon_comp(other_id, "SECRET_REASON", name="私密备选SECRET")
        memory.abandon_comp("custom:private", "玩家排除同行", name="SECRET_CUSTOM")
        summary = memory.jev_summary()
        self.assertNotIn("SECRET", json.dumps(summary, ensure_ascii=False))
        self.assertNotIn("私密", json.dumps(summary, ensure_ascii=False))
        self.assertEqual(summary["core_comp"], comp_id)
        self.assertEqual(summary["augments"], [aug_id])

        scan = {
            "stage": "4-2", "level": 8, "gold": 42, "hp": 50,
            "roster_ids": [champion_ids[0], {"name": "SECRET_NESTED"}, "未知自定义名字SECRET"],
            "roster_stars": {champion_ids[0]: 2, "SECRET_KEY": 3, "bad": "SECRET"},
            "traits": [{"id": trait_ids[0], "active": True},
                       {"id": {"x": "SECRET"}, "active": True}, "SECRET_TRAIT"],
            "equipped_items": [item_ids[0], {"id": "SECRET"}],
            "inventory_items": [["SECRET"], item_ids[0]],
            "chat": "SECRET_CHAT", "image": "SECRET_IMAGE", "match": "SECRET_ACCOUNT",
            "log_raw": "SECRET_LOG",
        }
        payload = {
            "mode": "locked",
            "default_detail": {
                "pace_badge": "自定义私密节奏SECRET",
                "tempo_plan": {"level_line": "私密等级笔记SECRET", "roll_line": "SECRET_ROLL"},
                "pacing_hint": "SECRET_PACING",
                "craftable_now": [
                    {"id": {"id": "SECRET"}, "for_unit": "SECRET_UNIT", "role": "SECRET",
                     "component_ids": [{"x": "SECRET"}]},
                    {"id": item_ids[0], "for_unit": "SECRET_UNIT", "role": "SECRET",
                     "component_ids": [item_ids[0]]},
                ],
            },
        }

        conn = Mock()
        conn.source_address = None
        conn.timeout = 4
        response = Mock(status=200)
        response.read.return_value = json.dumps(_answer()).encode()
        conn.getresponse.return_value = response
        factory = Mock(return_value=conn)
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1", "TYPESAFE_API_KEY": "test",
                                     "TYPESAFE_API_PROXY": "direct"}), \
             patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args))), \
             patch.object(jev.http.client, "HTTPSConnection", factory):
            advisor = jev.Advisor(jev.request)
            advisor.advise(scan, payload, self.catalog, [aug_id], "placement", None,
                           now=0, match_memory=memory)
            self.assertEqual(len(factory.call_args_list), 1)
            body = json.loads(conn.request.call_args.args[2].decode("utf-8"))
        serialized = json.dumps(body, ensure_ascii=False)
        for secret in ("SECRET", "私密", "custom:private", "未知自定义"):
            self.assertNotIn(secret, serialized)
        self.assertLessEqual(set(body["state"]) - jev.JEV_STATE_ALLOWLIST, set())
        mm = body["state"]["match_memory"]
        self.assertEqual(mm["core_comp"], comp_id)
        self.assertEqual(mm["augments"], [aug_id])
        self.assertTrue(all(row["reason"] in ABANDON_REASONS for row in mm.get("abandoned_comps", [])))
        self.assertTrue(all(row["comp"] in {comp_id, other_id} for row in mm.get("abandoned_comps", [])))
        self.assertIn("local_plan", body["state"])
        self.assertNotIn("SECRET", json.dumps(body["state"]["local_plan"], ensure_ascii=False))
        self.assertTrue(all("SECRET" not in str(v) for v in body["state"].get("local_plan", {}).values()))

        # Comps-mode payload injection through key_units/pace/fit_pct.
        comps_payload = {"mode": "comps", "items": [
            {"id": "custom:secret", "name": "SECRET_NAME",
             "key_units": [{"id": champion_ids[0]}, {"id": {"x": "SECRET"}}],
             "pace_badge": "SECRET_PACE", "fit_pct": {"secret": "SECRET"}},
            {"id": "custom:secret2", "name": "SECRET_NAME2",
             "key_units": [{"id": champion_ids[1]}], "pace_badge": "速8", "fit_pct": 88},
        ]}
        body_comps, labels_comps = jev.plan(scan, comps_payload, self.catalog, [], "win", None)
        self.assertIsNotNone(body_comps)
        comps_text = json.dumps(body_comps, ensure_ascii=False)
        self.assertNotIn("SECRET", comps_text)
        self.assertNotIn("custom:", comps_text)
        self.assertIn("team", labels_comps)

        # Augments-mode payload tags/fit_summary injection must not reach questions.
        aug_ids = list(self.catalog.entities["augments"])
        owned_ids = [aug_ids[0]]
        choices = aug_ids[1:4]
        aug_payload = {"mode": "augments", "items": [
            {"id": cid, "tags": "SECRET_TAG", "fit_summary": "SECRET_SUMMARY",
             "items": [{"secret": "SECRET"}]} for cid in choices
        ]}
        body_aug, labels_aug = jev.plan(scan, aug_payload, self.catalog, owned_ids, "win", None)
        self.assertIsNotNone(body_aug)
        aug_text = json.dumps(body_aug, ensure_ascii=False)
        self.assertNotIn("SECRET", aug_text)
        self.assertIn("augment", labels_aug)

        # Wire guard fails closed on unexpected objects/nested structures before connecting.
        with patch.object(jev.http.client, "HTTPSConnection") as never_connect:
            with self.assertRaises(ValueError):
                jev.request({"state": {"last_combat_roster": [{"x": "SECRET"}]}})
            never_connect.assert_not_called()

    def test_same_match_resets_preserve_24_request_budget(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp

        app = QApplication.instance() or QApplication(sys.argv[:1])
        calls = []

        def send(body):
            calls.append(body)
            key = next(iter(body.get("questions") or {}), "tempo")
            return _answer(key)

        session = SimpleNamespace(match="match-budget", paused=False, phase="InGame", poll=lambda: None)
        champions = list(self.catalog.entities["champions"])
        aug_ids = list(self.catalog.entities["augments"])
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                     "TYPESAFE_API_KEY": "test"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None):
            win = QtApp(start_hotkeys=False, session=session)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.jev = jev.Advisor(send)
                win.match_memory = MatchMemory()
                win.match_memory.begin_match()
                now = 1000.0
                with patch.object(jev.debug, "record", lambda *a, **kw: None), \
                     patch.object(jev.threading, "Thread",
                                  lambda target, args=(), **kw: SimpleNamespace(start=lambda: target(*args))):
                    # 20 non-augment requests with repeated same-match manual/OCR/window resets.
                    for i in range(20):
                        win._reset_match_progress(reason=("user_new_match" if i % 3 == 0 else
                                                         "auto_new_match" if i % 3 == 1 else "new_game_window"))
                        scan = {"stage": "5-1", "level": 8, "gold": 42,
                                "roster_ids": [champions[i], champions[i + 1]]}
                        win.jev.advise(scan, {"mode": "locked"}, self.catalog, [], "placement", None,
                                       now=now, match_memory=win.match_memory)
                        now += 100.0
                    self.assertEqual(len(calls), 20)
                    self.assertEqual(win.jev.used, 20)
                    # 4 augment requests (different stages to respect per-stage augment cap) reach the hard cap 24.
                    for j, stage in enumerate(("5-1", "5-2", "5-3", "6-1")):
                        win._reset_match_progress(reason="auto_new_match")
                        choices = aug_ids[j * 3: j * 3 + 3]
                        scan = {"stage": stage, "level": 8, "gold": 42,
                                "roster_ids": [champions[30 + j]]}
                        payload = {"mode": "augments", "items": [{"id": x} for x in choices]}
                        win.jev.advise(scan, payload, self.catalog, [], "placement", None,
                                       now=now, match_memory=win.match_memory)
                        now += 100.0
                    self.assertEqual(len(calls), 24)
                    self.assertEqual(win.jev.used, 24)
                    # Verify reset preserves budget and cooldown, then further attempts send nothing.
                    used_before = win.jev.used
                    next_before = win.jev.next_call
                    backoff_before = win.jev.backoff
                    win._reset_match_progress(reason="auto_new_match")
                    self.assertEqual(win.jev.used, used_before)
                    self.assertEqual(win.jev.next_call, next_before)
                    self.assertEqual(win.jev.backoff, backoff_before)
                    win.new_state()
                    self.assertEqual(win.jev.used, 24)
                    for j in range(5):
                        win._reset_match_progress(reason="auto_new_match")
                        scan = {"stage": "5-1", "level": 8, "gold": 42,
                                "roster_ids": [champions[40 + j], champions[50 + j]]}
                        win.jev.advise(scan, {"mode": "locked"}, self.catalog, [], "placement", None,
                                       now=now, match_memory=win.match_memory)
                        now += 100.0
                    self.assertEqual(len(calls), 24)
                    self.assertEqual(win.jev.used, 24)
            finally:
                win.close()
                app.processEvents()

    def test_log_discontinuity_keeps_same_match_budget_and_real_new_match_resets(self):
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        with tempfile.TemporaryDirectory(prefix="tde-memory-log-") as td, \
             patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args))):
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("InGame"))
            tracker = SessionTracker(log)
            tracker.poll()
            initial_match, initial_epoch = tracker.match, tracker.match_epoch
            self.assertIsNotNone(initial_match)
            memory = MatchMemory()
            memory.begin_match()
            calls = []

            def send(body):
                calls.append(body)
                key = next(iter(body.get("questions") or {}), "tempo")
                return _answer(key)

            advisor = jev.Advisor(send)
            advisor.used = 13
            advisor.next_call = 123.0
            advisor.backoff = 45.0
            advisor.augment_calls = {"5-1": 2}
            fake = SimpleNamespace(
                session=tracker, jev=advisor, match_memory=memory, capture_generation=0,
                game_frames=Mock(), _shop_retry=False,
                clear_board_scan=lambda: None, set_status=lambda text: None,
                _save_active_match_state=lambda: None, _saw_lobby_gap=False,
                _match_peak_stage=None, owned_augments=[], _reset_match_progress=Mock(),
            )
            # Mid-match log replacement/truncation must not start a new match epoch or clear budget.
            log.write_bytes(marker("InGame", 11))
            QtApp._poll_session(fake)
            self.assertIsNotNone(tracker.match)
            self.assertEqual(tracker.match_epoch, initial_epoch)
            self.assertEqual(advisor.used, 13)
            self.assertEqual(advisor.next_call, 123.0)
            self.assertEqual(advisor.backoff, 45.0)
            self.assertEqual(advisor.augment_calls, {"5-1": 2})
            # Transient missing log file (OSError): pauses, invalidates old responses, preserves budget.
            saved_path = tracker.path
            same_match_id = memory.match_id
            tracker.path = Path(td) / "missing-TFT.log"
            QtApp._poll_session(fake)
            tracker.path = saved_path
            self.assertTrue(tracker.uncertain and tracker.paused)
            self.assertEqual(advisor.used, 13)
            self.assertEqual(tracker.match_epoch, initial_epoch)
            self.assertEqual(memory.match_id, same_match_id)
            # Recovery of the same match clears uncertainty without starting a new epoch/budget.
            QtApp._poll_session(fake)
            self.assertFalse(tracker.uncertain or tracker.paused)
            self.assertEqual(advisor.used, 13)
            self.assertEqual(memory.match_id, same_match_id)
            # Real end-of-game then next InGame initializes the new match budget exactly once.
            with log.open("ab") as stream:
                stream.write(marker("EndOfGameSummary", 25))
            QtApp._poll_session(fake)
            self.assertTrue(tracker.paused)
            self.assertEqual(advisor.used, 13)
            gen_before_new = memory.export()["generation"]
            with log.open("ab") as stream:
                stream.write(marker("InGame", 32))
            QtApp._poll_session(fake)
            QtApp._poll_session(fake)
            self.assertFalse(tracker.paused)
            self.assertNotEqual(tracker.match, initial_match)
            self.assertEqual(tracker.match_epoch, initial_epoch + 1)
            self.assertEqual(advisor.used, 0)
            self.assertEqual(advisor.backoff, 0)
            self.assertEqual(advisor.next_call, 0)
            fake._reset_match_progress.assert_called_once_with(reason="auto_new_match")
            self.assertEqual(memory.export()["generation"], gen_before_new + 1)
            self.assertEqual(memory.token()[0], gen_before_new + 1)
            self.assertNotEqual(memory.match_id, same_match_id)
            self.assertIsNotNone(tracker.match)

    def test_async_late_result_rejected_and_final_overlay_displays_fresh_tip(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp

        app = QApplication.instance() or QApplication(sys.argv[:1])
        tasks = []
        answers = []

        def hold_thread(target, args=(), **kw):
            holder = SimpleNamespace(target=target, args=args)
            holder.start = lambda: tasks.append((holder.target, holder.args))
            return holder

        def send(body):
            answers.append(body)
            key = next(iter(body.get("questions") or {}), "tempo")
            return _answer(key)

        session = SimpleNamespace(match="match-ui", paused=False, phase="InGame", poll=lambda: None)
        champions = list(self.catalog.entities["champions"])
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                     "TYPESAFE_API_KEY": "test"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
             patch("tft_assistant.capture.is_foreground", return_value=True):
            win = QtApp(start_hotkeys=False, session=session)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.jev = jev.Advisor(send)
                win.match_memory = MatchMemory()
                win.match_memory.begin_match()
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)
                win.overlay_manual_show = True
                scan = {"stage": "4-2", "level": 8, "gold": 42,
                        "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                        "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan, None)
                with patch.object(jev.debug, "record", lambda *a, **kw: None), \
                     patch.object(jev.threading, "Thread", hold_thread):
                    # First request stays in flight.
                    win.update_overlay()
                    self.assertEqual(len(tasks), 1)
                    self.assertEqual(win.jev.used, 1)
                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                    # Exclude a comp in the same match while the request is in flight; memory revision changes.
                    excluded = win._build_board_overlay_payload()["items"][0]["id"]
                    version_before = win.match_memory.version()
                    win.toggle_exclude_comp(excluded)
                    self.assertNotEqual(win.match_memory.version(), version_before)
                    # The old success callback arrives late: it must be rejected and never shown.
                    target, args = tasks[0]
                    target(*args)
                    win.update_overlay()
                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                    tips = [w for w in win.overlay.findChildren(type(win.overlay.hud_label))
                            if w.text().startswith("Jev ·")]
                    self.assertEqual(tips, [])
                    # A fresh request under the new memory version is dispatched and displayed in the final UI.
                    fresh_scan = dict(scan, roster_ids=[champions[0], champions[1]])
                    win.last_board_scan = fresh_scan
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(fresh_scan, None)
                    win.jev.backoff = 0
                    win.jev.next_call = 0
                    win.update_overlay()
                    self.assertEqual(len(tasks), 2)
                    target, args = tasks[-1]
                    target(*args)
                    win.update_overlay()
                    self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                    self.assertTrue(any(w.text().startswith("Jev ·")
                                        for w in win.overlay.findChildren(type(win.overlay.hud_label))))
                    # Late 451 rejection after same-match invalidation still blocks and clears UI tip.
                    advisor = jev.Advisor(lambda body: (_ for _ in ()).throw(ConnectionError(451)))
                    with patch.object(jev.threading, "Thread",
                                      lambda target, args=(), **kw: SimpleNamespace(start=lambda: target(*args))):
                        advisor.advise(dict(scan, stage="5-1"), {"mode": "locked"}, self.catalog, [],
                                       "placement", None, now=0)
                    self.assertEqual(advisor.used, 1)
                    advisor.invalidate()
                    self.assertEqual(advisor.used, 1)
                    advisor._drain(40)
                    self.assertTrue(advisor.blocked)
                    self.assertFalse(advisor.visible)
                    self.assertEqual(advisor.used, 1)
            finally:
                win.close()
                app.processEvents()

    def _png_b64(self, size=(160, 40), color=(20, 30, 40)):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _fresh_shop_payload(self):
        from PIL import Image
        frame = Image.new("RGB", (3840, 2160), (12, 18, 24))
        frame.info["tde_window_capture"] = True
        champions = list(self.catalog.entities["champions"])
        scan = {"stage": "4-2", "level": 8, "gold": 42, "hp": 50,
                "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                "traits": [], "recap_units": [], "elapsed_ms": 80.0,
                "shop_units": ["A", None, "B", None, None],
                "shop_raw": ["", "阿璃", "", "", ""]}
        crop = jev.shop_crop(frame, scan)
        self.assertIsNotNone(crop)
        clean_scan = {key: value for key, value in scan.items()
                      if key not in ("shop_units", "shop_raw")}
        body, labels = jev.plan(clean_scan, {"mode": "locked"}, self.catalog, [], "placement", None)
        self.assertTrue(jev.add_review(body, labels, crop, self.catalog))
        return scan, body, labels, crop

    def test_request_wire_validator_rejects_each_invalid_category_without_connecting(self):
        from PIL import Image
        comp_id = self.catalog.pack["comps"][0]["id"]
        other_id = self.catalog.pack["comps"][1]["id"]
        aug_id = next(iter(self.catalog.entities["augments"]))
        champion_ids = list(self.catalog.entities["champions"])
        item_ids = list(self.catalog.entities["items"])
        memory = MatchMemory()
        memory.begin_match()
        memory.record_snapshot("4-2", hp=50, gold=42, level=8)
        memory.record_augment(aug_id)
        memory.set_core_comp(comp_id, stage="2-1")
        memory.abandon_comp(other_id, "玩家排除同行", stage="3-2")
        scan = {"stage": "4-2", "level": 8, "gold": 42, "roster_ids": [champion_ids[0]],
                "equipped_items": [item_ids[0]], "inventory_items": [item_ids[0]]}
        detail = {"craftable_now": [{"id": item_ids[0], "for_unit": "DA_19_Ahri", "role": "主C",
                                     "component_ids": [item_ids[0], item_ids[0]]}]}
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV_VISION": "1"}):
            valid_locked, _ = jev.plan(scan, {"mode": "locked", "default_detail": detail},
                                       self.catalog, [aug_id], "placement", None, match_memory=memory)
            valid_comps, _ = jev.plan(scan, {"mode": "comps", "items": [
                {"key_units": [{"id": champion_ids[0]}, {"id": champion_ids[1]}], "pace_badge": "速8", "fit_pct": 88},
                {"key_units": [{"id": champion_ids[0]}, {"id": champion_ids[2]}], "pace_badge": "速9", "fit_pct": 50},
            ]}, self.catalog, [], "win", None)
            aug_ids = list(self.catalog.entities["augments"])
            valid_aug, _ = jev.plan(scan, {"mode": "augments", "items": [{"id": x} for x in aug_ids[1:4]]},
                                    self.catalog, [aug_ids[0]], "win", None)
            _, valid_shop_raw, _, _ = self._fresh_shop_payload()
            # Positive validation consumes the one-time authorization for the raw shop body.
            jev._validate_wire_body(valid_shop_raw, vision_authorized=True)
            for valid in (valid_locked, valid_comps, valid_aug):
                self.assertIsNotNone(valid)
                jev._validate_wire_body(valid, vision_authorized=True)

        def mutate_locked(fn):
            body = deepcopy(valid_locked); fn(body); return body

        def mutate_memory(fn):
            return mutate_locked(lambda b: fn(b["state"]["match_memory"]))

        def fresh_shop():
            return self._fresh_shop_payload()[1]

        long_comps = sorted((self.catalog.pack.get("academy") or {}).get("comps", []),
                            key=lambda c: -len(str(c.get("id"))))[:4]
        long_augs = sorted(self.catalog.entities["augments"], key=len, reverse=True)[:4]
        memory_too_long = {"generation": 1, "core_comp": long_comps[0]["id"],
                           "augments": long_augs,
                           "abandoned_comps": [{"comp": c["id"], "reason": "玩家排除同行"} for c in long_comps[1:4]],
                           "recent": [{"stage": "8-9", "hp": 9999, "gold": 9999, "level": 99,
                                       "streak": 20, "trend": "hp+9999,gold+9999,lvl+99"} for _ in range(4)]}
        self.assertGreater(len(json.dumps(memory_too_long, ensure_ascii=False)), jev.JEV_MEMORY_MAX_CHARS)

        cases = {
            "top_level_unknown": mutate_locked(lambda b: b.update(extra="SECRET")),
            "missing_model": mutate_locked(lambda b: b.pop("model")),
            "missing_state": mutate_locked(lambda b: b.pop("state")),
            "missing_questions": mutate_locked(lambda b: b.pop("questions")),
            "state_unknown_field": mutate_locked(lambda b: b["state"].update(secret="SECRET")),
            "state_missing_required": mutate_locked(lambda b: b["state"].pop("goal")),
            "state_stage_nested": mutate_locked(lambda b: b["state"].update(stage={"x": "SECRET"})),
            "state_stage_stage1": mutate_locked(lambda b: b["state"].update(stage="1-4")),
            "state_goal_arbitrary": mutate_locked(lambda b: b["state"].update(goal="SECRET")),
            "state_list_nested": mutate_locked(lambda b: b["state"].update(last_combat_roster=[{"id": "SECRET"}])),
            "state_list_unknown_name": mutate_locked(lambda b: b["state"].update(last_combat_roster=["SECRET"])),
            "state_stars_bool": mutate_locked(lambda b: b["state"].update(last_known_stars={"x": True})),
            "state_core_builds_nested": mutate_locked(lambda b: b["state"].update(core_builds=[{"unit": {"id": "SECRET"}, "items": []}])),
            "state_local_plan_arbitrary": mutate_locked(lambda b: b["state"]["local_plan"].update(current="SECRET_PACING")),
            "state_local_plan_nested": mutate_locked(lambda b: b["state"]["local_plan"].update(levels={"x": "SECRET"})),
            "state_label_arbitrary": mutate_locked(lambda b: b["state"].update(label="SECRET")),
            "memory_missing_generation": mutate_memory(lambda m: m.pop("generation")),
            "memory_generation_bool": mutate_memory(lambda m: m.update(generation=True)),
            "memory_core_comp_dict": mutate_memory(lambda m: m.update(core_comp={"id": comp_id})),
            "memory_core_comp_unknown": mutate_memory(lambda m: m.update(core_comp="SECRET_CUSTOM")),
            "memory_core_comp_custom": mutate_memory(lambda m: m.update(core_comp="custom:private")),
            "memory_augment_nested": mutate_memory(lambda m: m.update(augments=[{"id": aug_id}])),
            "memory_augment_unknown": mutate_memory(lambda m: m.update(augments=["SECRET"])),
            "memory_abandoned_unknown_reason": mutate_memory(lambda m: m["abandoned_comps"][0].update(reason="SECRET")),
            "memory_abandoned_nested_comp": mutate_memory(lambda m: m["abandoned_comps"][0].update(comp={"id": other_id})),
            "memory_abandoned_extra_key": mutate_memory(lambda m: m["abandoned_comps"][0].update(extra="SECRET")),
            "memory_recent_stage_nested": mutate_memory(lambda m: m["recent"][0].update(stage={"x": "SECRET"})),
            "memory_recent_stage_stage1": mutate_memory(lambda m: m["recent"][0].update(stage="1-1")),
            "memory_recent_hp_bool": mutate_memory(lambda m: m["recent"][0].update(hp=True)),
            "memory_recent_hp_dict": mutate_memory(lambda m: m["recent"][0].update(hp={"x": 1})),
            "memory_recent_trend_arbitrary": mutate_memory(lambda m: m["recent"][0].update(trend="SECRET")),
            "memory_no_content_fields": mutate_memory(lambda m: [m.pop(k, None) for k in ("core_comp", "augments", "abandoned_comps", "recent")]),
            "memory_exceeds_480_chars": mutate_locked(lambda b: b["state"].update(match_memory=memory_too_long)),
            "questions_unknown_key": mutate_locked(lambda b: b["questions"].update(hack={"type": "choice"})),
            "questions_instructions_arbitrary": mutate_locked(lambda b: b["questions"]["tempo"].update(instructions="SECRET")),
            "questions_criteria_arbitrary": mutate_locked(lambda b: b["questions"]["tempo"]["criteria"].update(c0="SECRET")),
            "questions_criteria_nested": mutate_locked(lambda b: b["questions"]["tempo"]["criteria"].update(c0={"x": "SECRET"})),
            "questions_unknown_criteria_arbitrary": mutate_locked(lambda b: b["questions"]["tempo"]["criteria"].update(unknown="SECRET")),
            "team_criteria_arbitrary": (lambda b: (b["questions"]["team"]["criteria"].update(c0="SECRET"), b)[1])(deepcopy(valid_comps)),
            "team_criteria_literal_eval_comment": (lambda b: (
                b["questions"]["team"]["criteria"].update(
                    c0=b["questions"]["team"]["criteria"]["c0"] + " # SECRET"), b)[1])(deepcopy(valid_comps)),
            "augment_criteria_arbitrary": (lambda b: (b["questions"]["augment"]["criteria"].update(c0="SECRET"), b)[1])(deepcopy(valid_aug)),
        }
        shop_cases = {
            "shop_options_nested": lambda b: b["questions"]["shop"]["options"].update(u0={"x": "SECRET"}),
            "shop_criteria_mismatch": lambda b: b["questions"]["shop"]["criteria"].update(u0="SECRET"),
            "shop_without_assets": lambda b: b.pop("assets"),
            "assets_without_shop": lambda b: [b["questions"].pop("shop"), b["state"].pop("label")],
            "assets_without_label": lambda b: b["state"].pop("label"),
            "assets_extra_ref": lambda b: b["assets"].update(
                other=deepcopy(b["assets"]["fe7132a9-label"])),
            "assets_bad_base64": lambda b: b["assets"]["fe7132a9-label"].update(data_base64="!!!"),
            "assets_non_png": lambda b: b["assets"]["fe7132a9-label"].update(data_base64="U0VDUkVU"),
            "assets_no_token": lambda b: b.pop("_asset_token"),
            "assets_forged_token": lambda b: b.update(_asset_token="forged-token"),
            "assets_swapped_image": lambda b: b["assets"]["fe7132a9-label"].update(
                data_base64=self._png_b64(color=(90, 80, 70))),
        }
        factory = Mock()
        env = {"TDE_TW": "1", "TDE_JEV_VISION": "1", "TYPESAFE_API_KEY": "test",
               "TYPESAFE_API_PROXY": "direct"}
        with patch.dict(os.environ, env), patch.object(jev.http.client, "HTTPSConnection", factory):
            for name, body in cases.items():
                with self.subTest(case=name):
                    with self.assertRaises(ValueError):
                        jev.request(body)
                    factory.assert_not_called()
            for name, mutator in shop_cases.items():
                with self.subTest(case=name):
                    body = fresh_shop()
                    mutator(body)
                    with self.assertRaises(ValueError):
                        jev.request(body)
                    factory.assert_not_called()
            # Forged source flag only (arbitrary image, no live authorization) is rejected.
            forged_image = Image.new("RGB", (160, 40), (99, 88, 77))
            forged_image.info["tde_shop_crop"] = True
            forged_image._jev_asset_token = "forged-token"
            forged_body = fresh_shop()
            forged_body["assets"]["fe7132a9-label"]["data_base64"] = self._png_b64(color=(77, 66, 55))
            forged_body["_asset_token"] = "forged-token"
            with self.subTest(case="assets_forged_source_flag"):
                with self.assertRaises(ValueError):
                    jev.request(forged_body)
                factory.assert_not_called()
            # Same asset without vision authorization is rejected before connecting.
            with patch.dict(os.environ, {"TDE_JEV_VISION": "0"}):
                with self.subTest(case="assets_unlicensed_vision"):
                    with self.assertRaises(ValueError):
                        jev.request(fresh_shop())
                    factory.assert_not_called()

    def test_rotation_replay_same_match_markers_keep_epoch_budget_and_overlay(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []

        def factory(*args, **kwargs):
            conn = Mock()
            conn.source_address = None
            conn.timeout = 4
            conn._jev_uses_proxy = False

            def request(method, path, payload, headers):
                body = json.loads(payload.decode("utf-8"))
                bodies.append(body)
                key = next(iter(body.get("questions") or {}), "tempo")
                conn._pending = _answer(key)

            conn.request.side_effect = request
            response = Mock(status=200)
            response.read.side_effect = lambda *args: json.dumps(conn._pending).encode()
            conn.getresponse.return_value = response
            return conn

        with tempfile.TemporaryDirectory(prefix="tde-rotation-a-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                         "TYPESAFE_API_KEY": "test",
                                         "TYPESAFE_API_PROXY": "direct"}), \
                 patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
                 patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
                 patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
                 patch.object(QtApp, "save_strategy"), \
                 patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
                 patch("tft_assistant.capture.is_foreground", return_value=True), \
                 patch.object(jev.http.client, "HTTPSConnection", factory), \
                 patch.object(jev.debug, "record", lambda *a, **kw: None):
                win = QtApp(start_hotkeys=False, session=tracker)
                try:
                    for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                        timer = getattr(win, name, None)
                        if timer:
                            timer.stop()
                    win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                    win.window_picker.clear()
                    win.window_picker.addItem("TFT · 2560×1369")
                    win.window_picker.setCurrentIndex(0)
                    win.overlay_manual_show = True
                    champions = list(self.catalog.entities["champions"])
                    old_match, old_epoch = tracker.match, tracker.match_epoch
                    self.assertTrue(old_match)
                    scan = {"stage": "4-2", "level": 8, "gold": 42,
                            "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                            "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                    win.last_board_scan = scan
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(scan, None)
                    win.update_overlay()
                    deadline = time.time() + 3
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    win.update_overlay()
                    self.assertEqual(len(bodies), 1)
                    self.assertEqual(win.jev.used, 1)
                    self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                    gen_before = win.match_memory.generation
                    # Rotate log and replay old Frontend in first poll, old InGame(A) in second poll.
                    rotated = Path(td) / "TFT.log.1"
                    rotated.write_bytes(marker("Frontend", 5))
                    os.replace(rotated, log)
                    QtApp._poll_session(win)
                    self.assertEqual(tracker.match, old_match)
                    self.assertEqual(tracker.match_epoch, old_epoch)
                    self.assertEqual(win.jev.used, 1)
                    with log.open("ab") as stream:
                        stream.write(marker("InGame", 10))
                    QtApp._poll_session(win)
                    self.assertEqual(tracker.match, old_match)
                    self.assertFalse(tracker.paused)
                    self.assertEqual(tracker.match_epoch, old_epoch)
                    self.assertEqual(win.jev.used, 1)
                    self.assertEqual(win.match_memory.generation, gen_before)
                    self.assertEqual(len(bodies), 1)
                    win.update_overlay()
                    self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                    self.assertTrue(any(w.text().startswith("Jev ·")
                                        for w in win.overlay.findChildren(type(win.overlay.hud_label))))
                    # Same match continues under the preserved budget (not reset to 0).
                    scan2 = dict(scan, roster_ids=[champions[0], champions[1]])
                    win.last_board_scan = scan2
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(scan2, None)
                    win.jev.next_call = 0
                    win.jev.backoff = 0
                    win.jev.last_event = None
                    win.update_overlay()
                    deadline = time.time() + 3
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    win.update_overlay()
                    deadline = time.time() + 3
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    win.update_overlay()
                    self.assertEqual(len(bodies), 2)
                    self.assertEqual(win.jev.used, 2)
                finally:
                    win.close()
                    app.processEvents()

    def test_rotation_with_new_match_markers_detects_new_budget_and_overlay(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []

        def factory(*args, **kwargs):
            conn = Mock()
            conn.source_address = None
            conn.timeout = 4
            conn._jev_uses_proxy = False

            def request(method, path, payload, headers):
                body = json.loads(payload.decode("utf-8"))
                bodies.append(body)
                key = next(iter(body.get("questions") or {}), "tempo")
                conn._pending = _answer(key)

            conn.request.side_effect = request
            response = Mock(status=200)
            response.read.side_effect = lambda *args: json.dumps(conn._pending).encode()
            conn.getresponse.return_value = response
            return conn

        with tempfile.TemporaryDirectory(prefix="tde-rotation-b-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                         "TYPESAFE_API_KEY": "test",
                                         "TYPESAFE_API_PROXY": "direct"}), \
                 patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
                 patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
                 patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
                 patch.object(QtApp, "save_strategy"), \
                 patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
                 patch("tft_assistant.capture.is_foreground", return_value=True), \
                 patch.object(jev.http.client, "HTTPSConnection", factory), \
                 patch.object(jev.debug, "record", lambda *a, **kw: None):
                win = QtApp(start_hotkeys=False, session=tracker)
                try:
                    for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                        timer = getattr(win, name, None)
                        if timer:
                            timer.stop()
                    win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                    win.window_picker.clear()
                    win.window_picker.addItem("TFT · 2560×1369")
                    win.window_picker.setCurrentIndex(0)
                    win.overlay_manual_show = True
                    champions = list(self.catalog.entities["champions"])
                    old_match, old_epoch = tracker.match, tracker.match_epoch
                    scan_a = {"stage": "4-2", "level": 8, "gold": 42,
                              "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                              "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                    win.last_board_scan = scan_a
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(scan_a, None)
                    win.update_overlay()
                    deadline = time.time() + 3
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    win.update_overlay()
                    self.assertEqual(len(bodies), 1)
                    self.assertEqual(win.jev.used, 1)
                    gen_a = win.match_memory.generation
                    # Rotated log already contains A settlement + B start markers.
                    rotated = Path(td) / "TFT.log.1"
                    rotated.write_bytes(marker("EndOfGameSummary", 25) + marker("Frontend", 26)
                                        + marker("InGame", 32))
                    os.replace(rotated, log)
                    QtApp._poll_session(win)
                    self.assertEqual(tracker.match_epoch, old_epoch + 1)
                    self.assertNotEqual(tracker.match, old_match)
                    self.assertFalse(tracker.paused)
                    self.assertEqual(win.jev.used, 0)
                    self.assertEqual(win.match_memory.generation, gen_a + 1)
                    self.assertNotEqual(win.match_memory.match_id,
                                        "tde-match-%d" % gen_a)
                    # A repeated poll must not initialize the new match budget a second time.
                    QtApp._poll_session(win)
                    gen_b = win.match_memory.generation
                    self.assertEqual(win.jev.used, 0)
                    scan_b = {"stage": "5-1", "level": 8, "gold": 42,
                              "roster_ids": [champions[2], champions[3]], "equipped_items": [],
                              "inventory_items": [], "traits": [], "recap_units": [],
                              "shop_units": [None] * 5, "elapsed_ms": 80.0}
                    win.last_board_scan = scan_b
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(scan_b, None)
                    win.overlay_manual_show = True
                    win.update_overlay()
                    deadline = time.time() + 3
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    win.update_overlay()
                    self.assertEqual(len(bodies), 2)
                    self.assertEqual(win.jev.used, 1)
                    self.assertEqual(win.match_memory.generation, gen_b)
                    self.assertEqual(bodies[-1]["state"]["match_memory"]["generation"], gen_b)
                    self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                    self.assertTrue(any(w.text().startswith("Jev ·")
                                        for w in win.overlay.findChildren(type(win.overlay.hud_label))))
                    # Log disappears while in match B: pause/invalidate, then new match C resets once.
                    log.unlink()
                    QtApp._poll_session(win)
                    self.assertTrue(tracker.uncertain and tracker.paused)
                    self.assertIsNone(win.jev.visible)
                    win.update_overlay()
                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                    self.assertEqual(len(bodies), 2)
                    used_before = win.jev.used
                    self.assertEqual(used_before, 1)
                    gen_before_c = win.match_memory.generation
                    log.write_bytes(marker("Frontend", 40) + marker("InGame", 42))
                    QtApp._poll_session(win)
                    self.assertFalse(tracker.uncertain or tracker.paused)
                    self.assertEqual(tracker.match_epoch, old_epoch + 2)
                    self.assertEqual(win.jev.used, 0)
                    self.assertEqual(win.match_memory.generation, gen_before_c + 1)
                    QtApp._poll_session(win)
                    self.assertEqual(win.match_memory.generation, gen_before_c + 1)
                finally:
                    win.close()
                    app.processEvents()

    def test_jev_env_gate_unified_and_augment_dedupe_separate_from_revision(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp

        comp_id = self.catalog.pack["comps"][0]["id"]
        aug_ids = list(self.catalog.entities["augments"])
        memory = MatchMemory()
        memory.begin_match()
        memory.record_snapshot("4-2", hp=50, gold=42, level=8)
        # Revision changes when gold micro-adjusts; same augment candidates must not be re-billed.
        calls = []
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1"}), \
             patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args=(), **kw: SimpleNamespace(start=lambda: target(*args))):
            advisor = jev.Advisor(lambda body: calls.append(body) or _answer("augment"))
            scan = {"stage": "4-2", "level": 8, "gold": 42, "roster_ids": []}
            payload = {"mode": "augments", "items": [{"id": x} for x in aug_ids[1:4]]}
            advisor.advise(scan, payload, self.catalog, [aug_ids[0]], "win", None,
                           now=0, match_memory=memory)
            self.assertEqual(len(calls), 1)
            self.assertEqual(advisor.used, 1)
            memory.record_snapshot("4-2", hp=50, gold=43, level=8)
            self.assertGreater(memory.revision, 2)
            advisor.advise(scan, payload, self.catalog, [aug_ids[0]], "win", None,
                           now=10, match_memory=memory)
            self.assertEqual(len(calls), 1)
            self.assertEqual(advisor.used, 1)
            # Stage range restored to 2-9: stage 1-x is rejected, stage 2-9 accepted.
            self.assertIsNone(jev.plan({"stage": "1-4", "level": 4, "gold": 10},
                                       {"mode": "locked"}, self.catalog, [], "win", None))
            self.assertIsNotNone(jev.plan({"stage": "2-1", "level": 4, "gold": 10},
                                          {"mode": "locked"}, self.catalog, [], "win", None))
            self.assertIsNone(jev.plan({"stage": "10-1", "level": 9, "gold": 10},
                                       {"mode": "locked"}, self.catalog, [], "win", None))

        app = QApplication.instance() or QApplication(sys.argv[:1])
        with patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None):
            win = QtApp(start_hotkeys=False, session=None)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.jev = jev.Advisor(lambda body: calls.append(body) or _answer("tempo"))
                win.match_memory = MatchMemory()
                win.match_memory.begin_match()
                win.state.target_comp = comp_id
                memory_before = win.match_memory.export()
                with patch.dict(os.environ, {"TDE_JEV": "0"}):
                    QtApp._sync_jev_memory(win, self.catalog, {"stage": "4-2", "hp": 50, "gold": 42, "level": 8})
                    self.assertEqual(win.match_memory.export(), memory_before)
                    self.assertFalse(QtApp._jev_runtime_enabled(win))
                with patch.dict(os.environ, {"TDE_JEV": "1"}):
                    self.assertTrue(QtApp._jev_runtime_enabled(win))
                    QtApp._sync_jev_memory(win, self.catalog, {"stage": "4-2", "hp": 50, "gold": 42, "level": 8})
                    self.assertEqual(len(win.match_memory.export()["snapshots"]), 1)
                    win.jev.blocked = True
                    self.assertFalse(QtApp._jev_runtime_enabled(win))
            finally:
                win.close()
                app.processEvents()

    def _network_factory(self, bodies, headers_log=None):
        def factory(*args, **kwargs):
            conn = Mock()
            conn.source_address = None
            conn.timeout = 4
            conn._jev_uses_proxy = False

            def request(method, path, payload, headers):
                body = json.loads(payload.decode("utf-8"))
                bodies.append(body)
                if headers_log is not None:
                    headers_log.append(dict(headers))
                answers = {}
                for key in body.get("questions", {}):
                    pick = "u0" if key == "shop" else "c0"
                    answers[key] = {"type": "choice", "choice": pick, "confidence": 0.95}
                conn._pending = {"answers": answers}

            conn.request.side_effect = request
            response = Mock(status=200)
            response.read.side_effect = lambda *args: json.dumps(conn._pending).encode()
            conn.getresponse.return_value = response
            return conn
        return factory

    def test_valid_shop_review_real_request_deducts_budget_once_with_overlay(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []
        headers_log = []
        records = []
        with tempfile.TemporaryDirectory(prefix="tde-shop-vision-") as td, \
             patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
             patch("tft_assistant.capture.is_foreground", return_value=True), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies, headers_log)), \
             patch.object(jev.debug, "record", lambda event, **kw: records.append((event, kw))):
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            win = QtApp(start_hotkeys=False, session=tracker)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)
                win.overlay_manual_show = True
                champions = list(self.catalog.entities["champions"])
                scan = {"stage": "4-2", "level": 8, "gold": 42,
                        "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                        "traits": [], "recap_units": [], "elapsed_ms": 80.0,
                        "shop_units": ["A", None, "B", None, None],
                        "shop_raw": ["A", "凱", "B", "", ""]}
                from PIL import Image
                frame = Image.new("RGB", (3840, 2160), (12, 18, 24))
                frame.info["tde_window_capture"] = True
                crop = jev.shop_crop(frame, scan)
                self.assertIsNotNone(crop)
                # shop_crop returns a fresh pixel-only RGB image with no inherited source metadata.
                self.assertNotIn("tde_shop_crop", crop[1].info)
                self.assertNotIn("tde_window_capture", crop[1].info)
                self.assertTrue(getattr(crop[1], "_jev_asset_token", None))
                win.jev.observe(scan, crop)
                win.jev.observe(scan, crop)
                win.last_board_scan = scan
                win.last_board_scan_time = time.monotonic()
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 1)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.jev.blocked, False)
                sent = bodies[0]
                self.assertNotIn("_review_source", sent)
                self.assertNotIn("_asset_token", sent)
                self.assertEqual(sent["state"]["label"], "fe7132a9-label")
                self.assertIn("fe7132a9-label", sent["assets"])
                self.assertEqual(sent["assets"]["fe7132a9-label"]["type"], "image")
                self.assertIn("shop", sent["questions"])
                self.assertIn("options", sent["questions"]["shop"])
                self.assertTrue(sent["questions"]["shop"]["options"])
                self.assertTrue(headers_log and headers_log[0].get("TypeSafe-Danger-Zone-Images") == "true")
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                self.assertTrue(any(w.text().startswith("Jev ·")
                                    for w in win.overlay.findChildren(type(win.overlay.hud_label))))
                # Invalid plan is rejected at local precheck BEFORE budget deduction or dispatch.
                before_used = win.jev.used
                records.clear()
                win.jev.next_call = 0
                win.jev.backoff = 0
                win.jev.last_event = None
                win.jev.last_scan = None
                win.jev.current = None
                with patch.object(jev, "plan", return_value=({"model": "jev-latest",
                                                               "state": {}, "questions": {}},
                                                              {"tempo": {"c0": "x"}})):
                    bad_scan = dict(scan, roster_ids=[champions[1]])
                    win.last_board_scan = bad_scan
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(bad_scan, None)
                    win.update_overlay()
                self.assertEqual(win.jev.used, before_used)
                self.assertEqual(len(bodies), 1)
                self.assertTrue(any(event == "jev.payload_rejected" for event, _ in records))

                # Explicit clock advance past the 40s cooldown still reaches precheck and keeps budget.
                advisor = jev.Advisor(jev.request)
                plain_scan = {"stage": "4-2", "level": 8, "gold": 42,
                              "roster_ids": [champions[2]]}
                with patch.object(jev.threading, "Thread",
                                  lambda target, args=(), **kw: SimpleNamespace(start=lambda: target(*args))):
                    advisor.advise(plain_scan, {"mode": "locked"}, self.catalog, [], "placement", None,
                                   now=1000.0)
                self.assertEqual(advisor.used, 1)
                self.assertEqual(len(bodies), 2)
                records.clear()
                bad_factory = Mock()
                with patch.object(jev, "plan", return_value=({"model": "jev-latest",
                                                               "state": {}, "questions": {}},
                                                              {"tempo": {"c0": "x"}})), \
                     patch.object(jev.debug, "record", lambda event, **kw: records.append((event, kw))), \
                     patch.object(jev.http.client, "HTTPSConnection", bad_factory):
                    advisor.advise(dict(plain_scan, roster_ids=[champions[3]]), {"mode": "locked"},
                                   self.catalog, [], "placement", None, now=1100.0)
                self.assertEqual(advisor.used, 1)
                self.assertTrue(any(event == "jev.payload_rejected" for event, _ in records))
                bad_factory.assert_not_called()
            finally:
                win.close()
                app.processEvents()

    def test_shop_asset_one_time_authorization_blocks_swap_reuse_and_forged_flag(self):
        from PIL import Image, ImageDraw
        bodies = []
        factory = Mock(side_effect=self._network_factory(bodies))
        env = {"TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "1",
               "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}
        with patch.dict(os.environ, env):
            # 1) Swapped pixels with the same token: rejected before connection and before budget.
            scan, raw_body, labels, crop = self._fresh_shop_payload()
            swapped = crop[1].copy()
            ImageDraw.Draw(swapped).rectangle((0, 0, swapped.width - 1, swapped.height - 1), fill=(200, 10, 10))
            swapped._jev_asset_token = crop[1]._jev_asset_token
            swapped._jev_asset_b64 = crop[1]._jev_asset_b64
            advisor = jev.Advisor(jev.request)
            advisor.vision = True
            advisor.observe(scan, ((crop[0][0], crop[0][1], crop[0][2]), swapped))
            advisor.observe(scan, ((crop[0][0], crop[0][1], crop[0][2]), swapped))
            records = []
            with patch.object(jev.debug, "record", lambda event, **kw: records.append((event, kw))), \
                 patch.object(jev.http.client, "HTTPSConnection", factory):
                advisor.advise(scan, {"mode": "locked"}, self.catalog, [], "placement", None, now=0)
                self.assertEqual(advisor.used, 0)
                self.assertEqual(bodies, [])
                factory.assert_not_called()
                self.assertTrue(any(event == "jev.payload_rejected" for event, _ in records))
            swap_body = self._fresh_shop_payload()[1]
            swap_body["assets"]["fe7132a9-label"]["data_base64"] = self._png_b64(color=(200, 10, 10))
            calls_before = factory.call_count
            with patch.object(jev.http.client, "HTTPSConnection", factory):
                with self.assertRaises(ValueError):
                    jev.request(swap_body)
                self.assertEqual(factory.call_count, calls_before)

            # 2) Reusing an already consumed authorization: one send succeeds, replay fails closed.
            _, reuse_body, _, _ = self._fresh_shop_payload()
            calls_before = factory.call_count
            with patch.object(jev.http.client, "HTTPSConnection", factory):
                jev.request(reuse_body)
                self.assertEqual(len(bodies), 1)
                self.assertEqual(factory.call_count, calls_before + 1)
                with self.assertRaises(ValueError):
                    jev.request(reuse_body)
                self.assertEqual(len(bodies), 1)
                self.assertEqual(factory.call_count, calls_before + 1)
            # Reusing a consumed token through advise must not decrement budget or connect.
            advisor2 = jev.Advisor(jev.request)
            advisor2.vision = True
            scan2, raw2, _, reuse_crop = self._fresh_shop_payload()
            first_bodies = len(bodies)
            with patch.object(jev.http.client, "HTTPSConnection", factory):
                # First request through request directly consumes; then advise with same crop fails.
                jev.request(raw2)
                self.assertEqual(len(bodies), first_bodies + 1)
                used_crop = (reuse_crop[0], reuse_crop[1])
                advisor2.observe(scan2, used_crop)
                advisor2.observe(scan2, used_crop)
                records.clear()
                with patch.object(jev.debug, "record", lambda event, **kw: records.append((event, kw))):
                    advisor2.advise(scan2, {"mode": "locked"}, self.catalog, [], "placement", None, now=0)
                self.assertEqual(advisor2.used, 0)
                self.assertEqual(len(bodies), first_bodies + 1)
                self.assertTrue(any(event == "jev.payload_rejected" for event, _ in records))

            # 3) Forged source flag only (info['tde_shop_crop']=True / fake token attribute).
            forged_image = Image.new("RGB", (160, 40), (55, 66, 77))
            forged_image.info["tde_shop_crop"] = True
            forged_scan, forged_body, forged_labels, _ = self._fresh_shop_payload()
            self.assertFalse(jev.add_review(
                forged_body, forged_labels,
                ((1, "阿璃", ("A", None, "B", None, None)), forged_image), self.catalog))
            forged_image._jev_asset_token = "fake-token"
            self.assertFalse(jev.add_review(
                forged_body, forged_labels,
                ((1, "阿璃", ("A", None, "B", None, None)), forged_image), self.catalog))
            advisor3 = jev.Advisor(jev.request)
            advisor3.vision = True
            advisor3.observe(forged_scan, ((1, "阿璃", ("A", None, "B", None, None)), forged_image))
            advisor3.observe(forged_scan, ((1, "阿璃", ("A", None, "B", None, None)), forged_image))
            records.clear()
            calls_before = factory.call_count
            with patch.object(jev.debug, "record", lambda event, **kw: records.append((event, kw))), \
                 patch.object(jev.http.client, "HTTPSConnection", factory):
                advisor3.advise(forged_scan, {"mode": "locked"}, self.catalog, [], "placement", None, now=0)
                self.assertEqual(advisor3.used, 0)
                self.assertTrue(any(event == "jev.payload_rejected" for event, _ in records))
                self.assertEqual(factory.call_count, calls_before)
            forged_body = self._fresh_shop_payload()[1]
            forged_body["_asset_token"] = "forged-token"
            forged_body["assets"]["fe7132a9-label"]["data_base64"] = self._png_b64(color=(55, 66, 77))
            calls_before = factory.call_count
            with patch.object(jev.http.client, "HTTPSConnection", factory):
                with self.assertRaises(ValueError):
                    jev.request(forged_body)
                self.assertEqual(factory.call_count, calls_before)

    def test_request_reencodes_assets_strips_tail_and_rebuilds_canonical_payload(self):
        from PIL import Image
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV_VISION": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}):
            _, raw_body, labels, crop = self._fresh_shop_payload()
            self.assertIn("_asset_token", raw_body)
            canonical = jev.prepare_outbound_body(raw_body, vision_authorized=True)
        self.assertNotIn("_asset_token", canonical)
        self.assertNotIn("_review_source", canonical)
        self.assertIsNot(canonical, raw_body)
        raw_body["state"]["stage"] = "2-1"
        self.assertEqual(canonical["state"]["stage"], "4-2")
        self.assertEqual(canonical["state"]["label"], "fe7132a9-label")
        clean_b64 = canonical["assets"]["fe7132a9-label"]["data_base64"]
        clean_png = base64.b64decode(clean_b64)
        self.assertTrue(clean_png.endswith(b"IEND\xaeB`\x82"))
        # Direct _normalize_asset_data removes metadata/trailing payloads from same-pixel PNG.
        tailed_raw = clean_png + b"SECRET_TRAILING_PAYLOAD"
        norm_b64, norm_digest = jev._normalize_asset_data(base64.b64encode(tailed_raw).decode("ascii"))
        sent_norm = base64.b64decode(norm_b64)
        self.assertEqual(sent_norm, clean_png)
        self.assertNotIn(b"SECRET_TRAILING_PAYLOAD", sent_norm)
        self.assertEqual(norm_digest, hashlib.sha256(clean_png).hexdigest())
        # Raw request with a same-pixel PNG carrying trailing data: re-encoded, auth digest matches,
        # sent body is clean and contains no trailing payload.
        _, tail_body, _, _ = self._fresh_shop_payload()
        tail_b64 = base64.b64encode(
            base64.b64decode(tail_body["assets"]["fe7132a9-label"]["data_base64"]) + b"SECRET_TRAILING_PAYLOAD"
        ).decode("ascii")
        tail_body["assets"]["fe7132a9-label"]["data_base64"] = tail_b64
        bodies = []
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV_VISION": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies)):
            jev.request(tail_body)
        self.assertEqual(len(bodies), 1)
        sent = bodies[0]
        sent_png = base64.b64decode(sent["assets"]["fe7132a9-label"]["data_base64"])
        self.assertNotIn(b"SECRET_TRAILING_PAYLOAD", sent_png)
        self.assertTrue(sent_png.endswith(b"IEND\xaeB`\x82"))
        # Prepared canonical payload can be sent by request exactly once; replay is rejected.
        bodies2 = []
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV_VISION": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies2)):
            jev.request(canonical)
            self.assertEqual(len(bodies2), 1)
            with self.assertRaises(ValueError):
                jev.request(canonical)
            self.assertEqual(len(bodies2), 1)

    def test_settled_match_replay_and_empty_log_uncertain_flow_e2e(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []
        with tempfile.TemporaryDirectory(prefix="tde-settled-replay-") as td, \
             patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
             patch("tft_assistant.capture.is_foreground", return_value=True), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies)), \
             patch.object(jev.debug, "record", lambda *a, **kw: None):
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            win = QtApp(start_hotkeys=False, session=tracker)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)
                win.overlay_manual_show = True
                champions = list(self.catalog.entities["champions"])
                old_match, old_epoch = tracker.match, tracker.match_epoch
                gen_a = win.match_memory.generation
                self.assertTrue(old_match)
                scan_a = {"stage": "4-2", "level": 8, "gold": 42,
                          "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                          "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan_a
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_a, None)
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 1)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(bodies[0]["state"]["match_memory"]["generation"], gen_a)
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                # A settles: budget preserved, old response invalidated.
                with log.open("ab") as stream:
                    stream.write(marker("EndOfGameSummary", 20))
                QtApp._poll_session(win)
                self.assertIsNone(tracker.match)
                self.assertEqual(tracker.match_epoch, old_epoch)
                self.assertEqual(win.jev.used, 1)
                gen_after_settle = win.match_memory.generation
                self.assertIsNone(win.jev.visible)
                # Full history replay (including settled InGame A) must not resurrect A or reset budget.
                rotated = Path(td) / "TFT.log.1"
                rotated.write_bytes(marker("Frontend", 5) + marker("InGame", 10)
                                    + marker("EndOfGameSummary", 20))
                os.replace(rotated, log)
                QtApp._poll_session(win)
                self.assertIsNone(tracker.match)
                self.assertEqual(tracker.match_epoch, old_epoch)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.match_memory.generation, gen_after_settle)
                self.assertEqual(len(bodies), 1)
                self.assertIsNone(win.jev.visible)
                # B begins: fresh match memory + fresh 24-request budget exactly once.
                with log.open("ab") as stream:
                    stream.write(marker("Frontend", 26) + marker("InGame", 32))
                QtApp._poll_session(win)
                self.assertEqual(tracker.match_epoch, old_epoch + 1)
                self.assertNotEqual(tracker.match, old_match)
                self.assertFalse(tracker.paused)
                self.assertEqual(win.jev.used, 0)
                gen_b = win.match_memory.generation
                self.assertEqual(gen_b, gen_after_settle + 1)
                QtApp._poll_session(win)
                self.assertEqual(win.match_memory.generation, gen_b)
                self.assertEqual(win.jev.used, 0)
                scan_b = {"stage": "5-1", "level": 8, "gold": 42,
                          "roster_ids": [champions[2], champions[3]], "equipped_items": [],
                          "inventory_items": [], "traits": [], "recap_units": [],
                          "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan_b
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_b, None)
                win.overlay_manual_show = True
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 2)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(bodies[-1]["state"]["match_memory"]["generation"], gen_b)
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                match_b = tracker.match
                # Empty/truncated log during B: keep uncertain, pause, invalidate old responses.
                log.write_bytes(b"")
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(tracker.match, match_b)
                self.assertEqual(win.jev.used, 1)
                gen_b_uncertain = win.match_memory.generation
                self.assertIsNone(win.jev.visible)
                win.update_overlay()
                self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                self.assertEqual(len(bodies), 2)
                # Still empty poll must remain uncertain and must not resume or reset budget.
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.match_memory.generation, gen_b_uncertain)
                # Replay of old B markers without any new event must not clear uncertain either.
                log.write_bytes(marker("Frontend", 26) + marker("InGame", 32))
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.match_memory.generation, gen_b_uncertain)
                self.assertEqual(len(bodies), 2)
                # A genuinely new event (match C) clears uncertain and initializes new budget once.
                rotated_c = Path(td) / "TFT.log.2"
                rotated_c.write_bytes(marker("Frontend", 40) + marker("InGame", 42))
                os.replace(rotated_c, log)
                QtApp._poll_session(win)
                self.assertFalse(tracker.uncertain or tracker.paused)
                self.assertEqual(tracker.match_epoch, old_epoch + 2)
                self.assertEqual(win.jev.used, 0)
                self.assertEqual(win.match_memory.generation, gen_b_uncertain + 1)
                QtApp._poll_session(win)
                self.assertEqual(win.match_memory.generation, gen_b_uncertain + 1)
            finally:
                win.close()
                app.processEvents()

    def test_empty_log_new_ingame_without_boundary_stays_uncertain_until_trusted(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []
        with tempfile.TemporaryDirectory(prefix="tde-empty-new-b-") as td, \
             patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
             patch("tft_assistant.capture.is_foreground", return_value=True), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies)), \
             patch.object(jev.debug, "record", lambda *a, **kw: None):
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            win = QtApp(start_hotkeys=False, session=tracker)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)
                win.overlay_manual_show = True
                champions = list(self.catalog.entities["champions"])
                scan_a = {"stage": "4-2", "level": 8, "gold": 42,
                          "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                          "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan_a
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_a, None)
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 1)
                self.assertEqual(win.jev.used, 1)
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                match_a, epoch_a = tracker.match, tracker.match_epoch
                match_id_a = win.match_memory.match_id
                self.assertTrue(match_a)
                # A empties the log -> uncertain + paused, but A budget is only invalidated not reset.
                log.write_bytes(b"")
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(tracker.match, match_a)
                self.assertEqual(tracker.match_epoch, epoch_a)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.match_memory.match_id, match_id_a)
                win.jev.used = 7
                gen_uncertain = win.match_memory.generation
                # Recovery log contains ONLY a new InGame(B) marker with no boundary: must stay paused.
                log.write_bytes(marker("InGame", 30))
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(tracker.match, match_a)
                self.assertEqual(tracker.match_epoch, epoch_a)
                self.assertEqual(win.jev.used, 7)
                self.assertEqual(win.match_memory.match_id, match_id_a)
                self.assertEqual(win.match_memory.generation, gen_uncertain)
                win.update_overlay()
                self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                self.assertEqual(len(bodies), 1)
                # Repeated poll with still no boundary remains uncertain and keeps A memory/budget untouched.
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(win.jev.used, 7)
                self.assertEqual(win.match_memory.match_id, match_id_a)
                self.assertEqual(len(bodies), 1)
                # Trusted new-match basis arrives (non-game boundary followed by new InGame).
                with log.open("ab") as stream:
                    stream.write(marker("EndOfGameSummary", 31) + marker("Frontend", 32)
                                 + marker("InGame", 33))
                QtApp._poll_session(win)
                self.assertFalse(tracker.uncertain or tracker.paused)
                self.assertEqual(tracker.match_epoch, epoch_a + 1)
                self.assertNotEqual(tracker.match, match_a)
                # New match initializes budget + memory once, with nothing inherited from A.
                self.assertEqual(win.jev.used, 0)
                gen_b = win.match_memory.generation
                self.assertEqual(gen_b, gen_uncertain + 1)
                self.assertNotEqual(win.match_memory.match_id, match_id_a)
                self.assertEqual(win.match_memory.export()["snapshots"], [])
                self.assertIsNone(win.match_memory.export()["core_comp"])
                QtApp._poll_session(win)
                self.assertEqual(win.match_memory.generation, gen_b)
                self.assertEqual(win.jev.used, 0)
                # B request uses fresh budget/memory generation once and displays overlay tip.
                scan_b = {"stage": "5-1", "level": 8, "gold": 42,
                          "roster_ids": [champions[2], champions[3]], "equipped_items": [],
                          "inventory_items": [], "traits": [], "recap_units": [],
                          "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan_b
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_b, None)
                win.overlay_manual_show = True
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 2)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(win.match_memory.generation, gen_b)
                self.assertEqual(bodies[-1]["state"]["match_memory"]["generation"], gen_b)
                self.assertEqual(win.match_memory.export()["snapshots"][-1]["stage"], "5-1")
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
            finally:
                win.close()
                app.processEvents()

    def test_empty_log_same_timestamp_replay_with_boundary_completes_switch_once(self):
        from PySide6.QtWidgets import QApplication
        from tft_assistant import capture
        from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
        from tft_assistant.qt_ui.app import QtApp
        from tft_assistant.tw_session import SessionTracker

        def marker(phase, minute=10):
            return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
                    f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        app = QApplication.instance() or QApplication(sys.argv[:1])
        bodies = []
        with tempfile.TemporaryDirectory(prefix="tde-empty-same-ts-") as td, \
             patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1",
                                     "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct"}), \
             patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False), \
             patch("tft_assistant.qt_ui.app.load_overlay_prefs", return_value=dict(DEFAULT_OVERLAY_PREFS)), \
             patch("tft_assistant.qt_ui.app.save_overlay_prefs"), \
             patch.object(QtApp, "save_strategy"), \
             patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None), \
             patch("tft_assistant.capture.is_foreground", return_value=True), \
             patch.object(jev.http.client, "HTTPSConnection", self._network_factory(bodies)), \
             patch.object(jev.debug, "record", lambda *a, **kw: None):
            log = Path(td) / "TFT.log"
            log.write_bytes(marker("Frontend", 5) + marker("InGame", 10))
            tracker = SessionTracker(log)
            win = QtApp(start_hotkeys=False, session=tracker)
            try:
                for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
                    timer = getattr(win, name, None)
                    if timer:
                        timer.stop()
                win.windows = [capture.Window(1, "TFT", 2560, 1369)]
                win.window_picker.clear()
                win.window_picker.addItem("TFT · 2560×1369")
                win.window_picker.setCurrentIndex(0)
                win.overlay_manual_show = True
                champions = list(self.catalog.entities["champions"])
                scan_a = {"stage": "4-2", "level": 8, "gold": 42,
                          "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                          "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.last_board_scan = scan_a
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_a, None)
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 1)
                self.assertEqual(win.jev.used, 1)
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                match_a, epoch_a = tracker.match, tracker.match_epoch
                match_id_a = win.match_memory.match_id
                # A empties its log -> uncertain + paused; response invalidated but A context kept.
                log.write_bytes(b"")
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(tracker.match, match_a)
                self.assertEqual(tracker.match_epoch, epoch_a)
                self.assertEqual(win.match_memory.match_id, match_id_a)
                self.assertTrue(win.match_memory.export()["snapshots"])
                gen_uncertain = win.match_memory.generation
                win.jev.used = 7
                bodies_before = len(bodies)
                # Only InGame(B, ts=30) arrives without a boundary: stay paused, zero send.
                log.write_bytes(marker("InGame", 30))
                QtApp._poll_session(win)
                self.assertTrue(tracker.uncertain and tracker.paused)
                self.assertEqual(tracker.match, match_a)
                self.assertEqual(tracker.match_epoch, epoch_a)
                self.assertEqual(win.jev.used, 7)
                self.assertEqual(win.match_memory.match_id, match_id_a)
                self.assertEqual(win.match_memory.generation, gen_uncertain)
                win.update_overlay()
                self.assertEqual(len(bodies), bodies_before)
                self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                # Rotated log replays Frontend + same-timestamp InGame(B, ts=30).
                rotated = Path(td) / "TFT.log.1"
                rotated.write_bytes(marker("Frontend", 26) + marker("InGame", 30))
                os.replace(rotated, log)
                QtApp._poll_session(win)
                self.assertFalse(tracker.uncertain or tracker.paused)
                self.assertEqual(tracker.match, "2026.12.23-17.30.19:315")
                self.assertNotEqual(tracker.match, match_a)
                self.assertEqual(tracker.match_epoch, epoch_a + 1)
                self.assertEqual(win.jev.used, 0)
                gen_b = win.match_memory.generation
                self.assertEqual(gen_b, gen_uncertain + 1)
                self.assertNotEqual(win.match_memory.match_id, match_id_a)
                self.assertEqual(win.match_memory.export()["snapshots"], [])
                self.assertEqual(len(bodies), bodies_before)
                # Repeated poll must not initialize B a second time.
                QtApp._poll_session(win)
                self.assertEqual(win.jev.used, 0)
                self.assertEqual(win.match_memory.generation, gen_b)
                self.assertEqual(tracker.match_epoch, epoch_a + 1)
                # B sends with fresh memory generation and one fresh budget unit.
                scan_b = {"stage": "5-1", "level": 8, "gold": 42,
                          "roster_ids": [champions[2], champions[3]], "equipped_items": [],
                          "inventory_items": [], "traits": [], "recap_units": [],
                          "shop_units": [None] * 5, "elapsed_ms": 80.0}
                win.jev.next_call = 0
                win.jev.backoff = 0
                win.jev.last_event = None
                win.jev.last_scan = None
                win.last_board_scan = scan_b
                win.last_board_scan_time = time.monotonic()
                win.jev.observe(scan_b, None)
                win.overlay_manual_show = True
                win.update_overlay()
                deadline = time.time() + 3
                while win.jev.results.empty() and time.time() < deadline:
                    time.sleep(0.01)
                win.update_overlay()
                self.assertEqual(len(bodies), 2)
                self.assertEqual(win.jev.used, 1)
                self.assertEqual(bodies[-1]["state"]["match_memory"]["generation"], gen_b)
                self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
            finally:
                win.close()
                app.processEvents()

    def test_empty_log_recovery_buffer_slides_past_1024_markers(self):
        from tft_assistant.tw_session import SessionTracker, _MAX_RECOVERY_MARKERS

        def line(phase, stamp):
            return (f"[{stamp}][ 45]TFT: [Client] TFTLobbySubsystem_123: "
                    f"Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()

        with tempfile.TemporaryDirectory(prefix="tde-window-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(line("Frontend", "2026.12.23-17.05.00:315")
                            + line("InGame", "2026.12.23-17.10.00:315"))
            tracker = SessionTracker(log)
            tracker.poll()
            old_match, old_epoch = tracker.match, tracker.match_epoch
            self.assertTrue(old_match)
            # Empty log -> uncertain with active match retained.
            log.write_bytes(b"")
            tracker.poll()
            self.assertTrue(tracker.uncertain and tracker.paused)
            # More than 1024 recovery markers arrive at once; only the newest tail fits.
            chunks = []
            for i in range(_MAX_RECOVERY_MARKERS + 50):
                stamp = f"2026.12.23-18.{i // 60:02d}.{i % 60:02d}:315"
                chunks.append(line("Frontend", stamp))
            chunks.append(line("Frontend", "2026.12.23-19.00.00:315"))
            chunks.append(line("InGame", "2026.12.23-19.01.00:315"))
            log.write_bytes(b"".join(chunks))
            tracker.poll()
            self.assertFalse(tracker.uncertain or tracker.paused)
            self.assertEqual(tracker.match, "2026.12.23-19.01.00:315")
            self.assertNotEqual(tracker.match, old_match)
            self.assertEqual(tracker.match_epoch, old_epoch + 1)
            self.assertLessEqual(len(tracker._recovery_markers), _MAX_RECOVERY_MARKERS)
            self.assertEqual(tracker._recovery_markers, [])
            # Repeated poll keeps the single B epoch untouched.
            tracker.poll()
            self.assertEqual(tracker.match, "2026.12.23-19.01.00:315")
            self.assertEqual(tracker.match_epoch, old_epoch + 1)

    def test_production_assets_and_tracked_runtime_snapshot_untouched(self):
        before_data = _snapshot_tree(DATA)
        before_assets = _snapshot_tree(DATA / "assets")
        pointer = DATA / "current.json"
        before_pointer = pointer.read_bytes() if pointer.is_file() else None
        old_env = os.environ.get("TDE_ASSETS_ROOT")
        try:
            os.environ.pop("TDE_ASSETS_ROOT", None)
            memory = MatchMemory()
            memory.begin_match()
            memory.record_snapshot("4-2", hp=50, gold=42, level=8)
            memory.record_augment("DA_CommerceCore", name="商業頭腦")
            memory.set_core_comp("431000", name="陣容A")
            memory.abandon_comp("431001", "玩家排除同行", name="陣容B")
            _ = memory.summary()
            _ = memory.jev_summary()
            _ = jev.sanitize_match_memory(memory.jev_summary(), self.catalog)
            _catalog = DataStore().load()
            self.assertEqual(_snapshot_tree(DATA / "assets"), before_assets)
            self.assertEqual(_snapshot_tree(DATA), before_data)
            if before_pointer is not None:
                self.assertEqual(pointer.read_bytes(), before_pointer)
        finally:
            if old_env is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = old_env
        self.assertEqual(_snapshot_tree(DATA / "assets"), self._production_assets_before)
        self.assertEqual(_snapshot_tree(DATA), self._data_tree_before)
        if self._current_json_before is not None:
            self.assertEqual(pointer.read_bytes(), self._current_json_before)


if __name__ == "__main__":
    unittest.main()
