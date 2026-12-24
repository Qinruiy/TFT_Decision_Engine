"""Offline tests for the pure in-memory single-match memory module and its Jev integration."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch

from tft_assistant import jev
from tft_assistant.data import DATA, DataStore
from tft_assistant.match_memory import MatchMemory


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
        cls._production_assets_before = _snapshot_tree(DATA / "assets")
        pointer = DATA / "current.json"
        cls._current_json_before = pointer.read_bytes() if pointer.is_file() else None
        cls._env_patch = patch.dict(os.environ, {"TDE_TW": "1", "QT_QPA_PLATFORM": "offscreen"})
        cls._env_patch.start()
        os.environ.pop("TDE_JEV", None)
        os.environ.pop("TDE_JEV_VISION", None)
        os.environ.pop("TYPESAFE_API_KEY", None)
        cls.catalog = DataStore().load()

    @classmethod
    def tearDownClass(cls):
        try:
            assert _snapshot_tree(DATA / "assets") == cls._production_assets_before
            pointer = DATA / "current.json"
            after = pointer.read_bytes() if pointer.is_file() else None
            assert after == cls._current_json_before
        finally:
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

        self.assertTrue(memory.abandon_comp("comp-c", "同行太多", name="阵容C", stage="3-2"))
        self.assertFalse(memory.abandon_comp("comp-c", "同行太多", name="阵容C", stage="3-2"))
        self.assertFalse(memory.abandon_comp("comp-c", "变阵成本高", name="阵容C", stage="3-3"))
        rows = [row for row in memory.export()["abandoned_comps"] if row["comp"] == "comp-c"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "变阵成本高")
        self.assertTrue(memory.reinstate_comp("comp-c"))
        self.assertFalse(memory.reinstate_comp("comp-c"))

        self.assertTrue(memory.clear_core_comp(reason="主动解锁", stage="4-1"))
        self.assertIsNone(memory.export()["core_comp"])
        row_b = [row for row in memory.export()["abandoned_comps"] if row["comp"] == "comp-b"][0]
        self.assertEqual(row_b["reason"], "主动解锁")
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

        # Concurrent writers remain bounded and consistently sequenced.
        memory.begin_match()
        def writer(offset):
            for i in range(25):
                memory.record_snapshot(f"2-{offset}", hp=50 - i, gold=i, level=4, now=i)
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
        memory.record_snapshot("4-2", hp=50, gold=42, level=8, streak=-1, now=1)
        memory.record_augment("DA_CommerceCore", name="商業頭腦", stage="2-1")
        memory.set_core_comp("comp-a", name="核心陣容A", stage="3-1")
        memory.abandon_comp("comp-b", "同行太多", name="備選陣容B", stage="3-2")
        memory.record_snapshot("4-3", hp=44, gold=47, level=8, now=2)

        scan = dict(stage="4-2", level=8, gold=42, hp=50, chat="SECRET_CHAT", image="SECRET_IMAGE",
                    match="SECRET_ACCOUNT", log_raw="SECRET_LOG")
        with patch.dict(os.environ, {"TDE_TW": "1", "TDE_JEV": "1", "TYPESAFE_API_KEY": "test"}):
            body, _labels = jev.plan(scan, {"mode": "locked"}, self.catalog, ["DA_CommerceCore"],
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
        self.assertNotIn("assets", body)
        self.assertLessEqual(len(json.dumps(memory_state, ensure_ascii=False)), jev.JEV_MEMORY_MAX_CHARS)
        self.assertEqual(memory_state["generation"], memory.generation)
        self.assertEqual(memory_state["core_comp"], "核心陣容A")
        self.assertEqual(memory_state["augments"], ["商業頭腦"])

        # Extra/forged fields and overlong strings are dropped by the explicit allowlist projection.
        forged = {
            "generation": 2, "core_comp": "A" * 200, "screenshot": "SECRET",
            "augments": ["x" * 200, "dup", "dup"],
            "abandoned_comps": [{"comp": "c" * 200, "reason": "r" * 200, "account": "SECRET"}],
            "recent": [{"stage": "4-2", "hp": 50, "gold": 42, "level": 8, "streak": -1,
                        "trend": "hp-1", "log_raw": "SECRET"} for _ in range(10)],
            "logs": "SECRET",
        }
        clean = jev.sanitize_match_memory(forged)
        self.assertLessEqual(set(clean) - jev.JEV_MEMORY_ALLOWLIST, set())
        self.assertNotIn("SECRET", json.dumps(clean, ensure_ascii=False))
        self.assertLessEqual(len(json.dumps(clean, ensure_ascii=False)), jev.JEV_MEMORY_MAX_CHARS)
        self.assertTrue(all(len(text) <= 48 for text in [clean["core_comp"], *clean["augments"]]))

        # Without memory the field is absent, and with Jev off configured() stays None.
        with patch.dict(os.environ, {"TDE_TW": "1"}):
            os.environ.pop("TDE_JEV", None)
            os.environ.pop("TYPESAFE_API_KEY", None)
            self.assertIsNone(jev.Advisor.configured())
            no_memory, _ = jev.plan(scan, {"mode": "locked"}, self.catalog, ["DA_CommerceCore"],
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
            advisor.advise(scan, {"mode": "locked"}, self.catalog, ["DA_CommerceCore"],
                           "placement", None, now=0, match_memory=memory)
        self.assertEqual(len(calls), 1)
        self.assertIn("match_memory", calls[0]["state"])
        self.assertNotIn("SECRET", json.dumps(calls[0], ensure_ascii=False))

        calls_plain = []
        with patch.object(jev.debug, "record", lambda *a, **kw: None), \
             patch.object(jev.threading, "Thread",
                          lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args))):
            advisor_plain = jev.Advisor(lambda body: calls_plain.append(body) or _answer())
            advisor_plain.advise(scan, {"mode": "locked"}, self.catalog, ["DA_CommerceCore"],
                                 "placement", None, now=0)
        self.assertEqual(len(calls_plain), 1)
        self.assertNotIn("match_memory", calls_plain[0]["state"])

    def test_app_sync_helper_only_runs_with_match_memory_and_respects_resets(self):
        from tft_assistant.qt_ui.app import QtApp

        dummy_disabled = SimpleNamespace(match_memory=None, owned_augments=["DA_CommerceCore"],
                                         state=SimpleNamespace(target_comp=None),
                                         excluded_comps={"comp-a"})
        self.assertIsNone(QtApp._sync_jev_memory(dummy_disabled, self.catalog, {"stage": "4-2"}))

        comps = self.catalog.pack["comps"]
        self.assertGreaterEqual(len(comps), 2)
        first, second = comps[0]["id"], comps[1]["id"]
        aug_id = next(iter(self.catalog.entities["augments"]))
        memory = MatchMemory()
        memory.begin_match()
        dummy = SimpleNamespace(match_memory=memory, owned_augments=[aug_id],
                                state=SimpleNamespace(target_comp=first),
                                excluded_comps={second})
        scan = {"stage": "4-2", "hp": 50, "gold": 42, "level": 8}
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
        QtApp._sync_jev_memory(dummy, self.catalog, {"stage": "4-3", "hp": 44, "gold": 47, "level": 8})
        abandoned = {row["comp"]: row["reason"] for row in memory.export()["abandoned_comps"]}
        self.assertEqual(abandoned.get(first), "切换锁阵目标")
        memory.begin_match()
        self.assertFalse(memory.is_current(*old_token))
        self.assertEqual(memory.export()["snapshots"], [])

    def test_production_assets_and_tracked_runtime_snapshot_untouched(self):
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
            memory.set_core_comp("comp-a", name="陣容A")
            memory.abandon_comp("comp-b", "同行太多", name="陣容B")
            _ = memory.summary()
            _ = memory.jev_summary()
            _ = jev.sanitize_match_memory(memory.jev_summary())
            _catalog = DataStore().load()
            self.assertEqual(_snapshot_tree(DATA / "assets"), before_assets)
            if before_pointer is not None:
                self.assertEqual(pointer.read_bytes(), before_pointer)
        finally:
            if old_env is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = old_env
        self.assertEqual(_snapshot_tree(DATA / "assets"), self._production_assets_before)
        if self._current_json_before is not None:
            self.assertEqual(pointer.read_bytes(), self._current_json_before)


if __name__ == "__main__":
    unittest.main()
