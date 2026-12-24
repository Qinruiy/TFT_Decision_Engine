"""Offline tests for the lightweight recognition-decision state machine pipeline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from tft_assistant import capture, jev
from tft_assistant.data import DATA, DataStore
from tft_assistant.decision_pipeline import (
    DecisionPipeline,
    Phase,
    decide_session_change,
    is_empty_lobby_frame,
    is_new_match_transition,
    is_suspected_scout_frame,
)
from tft_assistant.overlay_model import DEFAULT_OVERLAY_PREFS
from tft_assistant.tw_session import SessionTracker


def _snapshot_tree(root: Path):
    """Hash every file and directory under root, including git-ignored runtime paths."""
    root = Path(root)
    if not root.exists():
        return ("absent", ())
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        entries.append(("dir", rel_dir))
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            entries.append(("file", rel, path.stat().st_size,
                            hashlib.sha256(path.read_bytes()).hexdigest()))
    return ("present", tuple(entries))


def _marker(phase, minute=10):
    return (f"[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] "
            f"TFTLobbySubsystem_123: Entering LobbyState[ETFTLobbyState::{phase}]\r\n").encode()


def _answer(key="tempo", pick="c0", confidence=0.9):
    if key == "team":
        pick = "c0"
    return {"answers": {key: {"type": "choice", "choice": pick, "confidence": confidence}}}


class _DetailStub:
    def __init__(self, visible=False):
        self.visible = visible
        self.excluded_from_capture = False

    def isVisible(self):
        return self.visible

    def hide_popup(self):
        self.visible = False


class _OverlayStub:
    def __init__(self, detail):
        self.visible = True
        self.excluded_from_capture = True
        self.detail_popup = detail
        self.calls = []

    def isVisible(self):
        return self.visible

    def update_structured(self, payload, show, catalog=None):
        self.calls.append(("update_structured", show))
        self.visible = bool(show)
        self.excluded_from_capture = bool(show)

    def update(self, hint, show):
        self.calls.append(("update", show))
        self.visible = bool(show)

    def hide_overlay(self):
        self.calls.append(("hide_overlay",))
        self.visible = False


@unittest.skipUnless((DATA / "current.json").exists(), "requires local S19 catalog")
class DecisionPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls._data_before = _snapshot_tree(DATA)
        cls._assets_before = _snapshot_tree(DATA / "assets")
        cls._pointer_before = (DATA / "current.json").read_bytes()
        cls._old_env = {
            key: os.environ.get(key)
            for key in ("QT_QPA_PLATFORM", "TDE_TW", "TDE_JEV", "TDE_JEV_VISION",
                        "TYPESAFE_API_KEY", "TYPESAFE_API_PROXY", "TDE_ASSETS_ROOT")
        }
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ.pop("TDE_JEV", None)
        os.environ.pop("TDE_JEV_VISION", None)
        os.environ.pop("TYPESAFE_API_KEY", None)
        cls.qapp = QApplication.instance() or QApplication(sys.argv[:1])
        cls.catalog = DataStore().load()
        from scripts.offline_assets import ensure_test_assets
        ensure_test_assets(cls.catalog)

    @classmethod
    def tearDownClass(cls):
        try:
            assert _snapshot_tree(DATA) == cls._data_before, "full data/ snapshot changed"
            assert _snapshot_tree(DATA / "assets") == cls._assets_before, "production data/assets changed"
            assert (DATA / "current.json").read_bytes() == cls._pointer_before
        finally:
            for key, value in cls._old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def _real_app(self, *, session=None, env=None):
        from tft_assistant.qt_ui import app as app_module
        from tft_assistant.qt_ui.app import QtApp

        values = {
            "QT_QPA_PLATFORM": "offscreen",
            "TDE_TW": "1",
            "TDE_JEV": "0",
            "TDE_JEV_VISION": "0",
            "TYPESAFE_API_KEY": "test",
            "TYPESAFE_API_PROXY": "direct",
        }
        if env:
            values.update(env)
        self.enterContext(patch.dict(os.environ, values))
        self.enterContext(patch("tft_assistant.qt_ui.app.DailyCompUpdater.due", return_value=False))
        self.enterContext(patch("tft_assistant.qt_ui.app.load_overlay_prefs",
                                return_value=dict(DEFAULT_OVERLAY_PREFS)))
        self.enterContext(patch("tft_assistant.qt_ui.app.save_overlay_prefs"))
        self.enterContext(patch.object(QtApp, "save_strategy"))
        self.enterContext(patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None))
        self.enterContext(patch.object(QtApp, "prepare_board_scanner", lambda self: None))
        self.enterContext(patch.object(app_module.debug, "record", lambda *a, **kw: None))
        self.enterContext(patch.object(app_module.debug, "get_log", lambda: None))
        self.enterContext(patch("tft_assistant.capture.is_foreground", return_value=True))
        from PySide6.QtCore import QTimer
        # Avoid lingering singleShot callbacks bound to closed windows at test exit.
        with patch.object(QTimer, "singleShot", lambda *a, **kw: None):
            win = QtApp(start_hotkeys=False, session=session)
        self.addCleanup(self._close_app, win)
        for name in ("_auto_timer", "_shop_timer", "_drain_timer", "_aug_cursor_timer", "_update_timer"):
            timer = getattr(win, name, None)
            if timer:
                timer.stop()
        win.windows = [capture.Window(1, "TFT", 2560, 1369)]
        win.window_picker.clear()
        win.window_picker.addItem("TFT · 2560×1369")
        win.window_picker.setCurrentIndex(0)
        return win

    def _close_app(self, win):
        try:
            win.close()
        except Exception:
            pass
        self.qapp.processEvents()

    def test_phase_transitions_full_and_paused_uncertain_paths(self):
        pipeline = DecisionPipeline()
        self.assertEqual(pipeline.phase, Phase.PAUSED)
        self.assertEqual(
            pipeline.set_session_state(paused=True, uncertain=False, match_active=True),
            Phase.PAUSED,
        )
        self.assertFalse(pipeline.capture_allowed())
        pipeline.set_session_state(paused=True, uncertain=True, match_active=True)
        self.assertEqual(pipeline.phase, Phase.UNCERTAIN)
        blocked = pipeline.decide_jev_trigger(
            runtime_enabled=True, uncertain=True, paused=True, should_show=True,
            active=True, has_match=True, live_scan_matches=True, scan_age=1.0,
        )
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reason, "uncertain")
        self.assertEqual(pipeline.phase, Phase.UNCERTAIN)
        self.assertFalse(pipeline.capture_allowed())

        self.assertEqual(
            pipeline.set_session_state(paused=False, uncertain=False, match_active=True),
            Phase.CAPTURE,
        )
        self.assertTrue(pipeline.capture_allowed())
        self.assertEqual(pipeline.begin_ocr(), Phase.OCR_SCAN)
        frame = pipeline.verify_frame(
            {"stage": "4-2", "level": 8, "gold": 42,
             "shop_units": ["A", None, None, None, None],
             "traits": [], "equipped_items": [], "inventory_items": [],
             "recap_units": [], "augment_choices": []},
            "auto", {}, now_ts=10.0, empty_streak=0, pending_scout_ts=0.0,
        )
        self.assertFalse(frame.skip)
        self.assertEqual(pipeline.phase, Phase.SELF_VERIFY)
        self.assertEqual(pipeline.begin_rule_decide(), Phase.RULE_DECIDE)
        stale = pipeline.decide_jev_trigger(
            runtime_enabled=True, should_show=True, active=True, has_match=True,
            live_scan_matches=True, scan_age=11.0,
        )
        self.assertFalse(stale.allowed)
        self.assertEqual(stale.reason, "scan_too_old")
        allowed = pipeline.decide_jev_trigger(
            runtime_enabled=True, should_show=True, active=True, has_match=True,
            live_scan_matches=True, scan_age=2.0,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(pipeline.phase, Phase.JEV_TRIGGER)
        result = pipeline.render(
            rendered=True, should_show=True, jev_triggered=True,
            warning="", payload_present=True,
        )
        self.assertEqual(result.phase, Phase.RENDER)
        self.assertEqual(pipeline.phase, Phase.RENDER)
        self.assertTrue(result.jev_triggered)
        self.assertFalse(result.has_capture_warning)
        expected = [
            Phase.PAUSED, Phase.UNCERTAIN, Phase.CAPTURE, Phase.OCR_SCAN,
            Phase.SELF_VERIFY, Phase.RULE_DECIDE, Phase.JEV_TRIGGER, Phase.RENDER,
        ]
        indices = [pipeline.transitions.index(phase) for phase in expected]
        self.assertEqual(indices, sorted(indices))

        # Pure session decision table: same-match pause/uncertainty never resets budget.
        self.assertIsNone(decide_session_change("m1", False, 1, "m1", False, 1, False))
        uncertain = decide_session_change("m1", False, 1, "m1", True, 1, True)
        self.assertEqual(uncertain.phase, Phase.UNCERTAIN)
        self.assertFalse(uncertain.reset_budget)
        self.assertTrue(uncertain.invalidate_jev)
        self.assertTrue(uncertain.uncertain_in_match)
        self.assertFalse(uncertain.clear_scan)
        new_match = decide_session_change("m1", False, 1, "m2", False, 2, False)
        self.assertEqual(new_match.phase, Phase.CAPTURE)
        self.assertTrue(new_match.new_match and new_match.reset_budget)
        self.assertTrue(new_match.begin_memory and new_match.reset_progress)

        # Scan classifiers moved to the pure module still detect lobby/scout/new-match.
        self.assertTrue(is_empty_lobby_frame({"stage": None, "level": None, "gold": None}))
        self.assertTrue(is_new_match_transition({"stage": "5-2", "level": 8}, {"stage": "1-3", "level": 2}))
        home = {"stage": "3-5", "traits": [{"id": "A", "active": True}, {"id": "B", "active": True}]}
        opp = {"stage": "3-5", "traits": [{"id": "C", "active": True}, {"id": "D", "active": True}]}
        self.assertTrue(is_suspected_scout_frame(home, opp))

    def test_empty_shop_single_retry_abnormal_guard_and_real_queue_chain(self):
        pipeline = DecisionPipeline()
        first = pipeline.verify_shop_ocr([None] * 5, ["A"] * 5, session_active=True)
        self.assertTrue(first.retry_allowed)
        self.assertTrue(first.blank and first.previous_had_items)
        self.assertEqual(first.retry_attempts, 1)
        self.assertTrue(pipeline.shop_retry_pending)
        self.assertTrue(pipeline.consume_shop_retry())
        second = pipeline.verify_shop_ocr([None] * 5, [None] * 5, session_active=True)
        self.assertFalse(second.retry_allowed)
        self.assertEqual(second.retry_attempts, 0)
        self.assertFalse(pipeline.shop_retry_pending)
        for _ in range(8):
            more = pipeline.verify_shop_ocr([None] * 5, [None] * 5, session_active=True)
            self.assertFalse(more.retry_allowed)
        pipeline.reset_shop_retry()
        for bad in (None, 123, {"x": 1}, "corrupt"):
            abnormal = pipeline.verify_shop_ocr(bad, ["A"] * 5, session_active=True)
            self.assertFalse(abnormal.retry_allowed)
        pipeline.reset_shop_retry()
        self.assertFalse(
            pipeline.verify_shop_ocr([None] * 5, ["A"] * 5, session_active=False).retry_allowed)

        # Real QtApp shop_tick/drain_shop_scan + real Queue; only external OCR image/scan replaced.
        session = SimpleNamespace(match="fake-match", paused=False, phase="InGame",
                                  uncertain=False, poll=lambda: None)
        win = self._real_app(session=session, env={"TDE_JEV": "0", "TDE_TW": "1"})
        scanner = SimpleNamespace(
            scan_shop_strip=Mock(return_value={
                "shop_units": [None] * 5,
                "shop_raw": [""] * 5,
                "elapsed_ms": 5,
            }),
        )
        win._shop_retry = False
        win._last_shop_fingerprint = None
        win.auto_board_scan = True
        win.overlay_enabled = True
        win.shop_highlight_enabled = False
        win.collab_shop_highlight = False
        win.shop_scan_busy = False
        win.board_scan_busy = False
        win.busy = False
        win._active_aug_session = None
        win.last_board_scan = {
            "stage": "3-2",
            "shop_units": ["DA_Yone19"] * 5,
            "shop_raw": [""] * 5,
            "shop_upgrade_ready": [False] * 5,
        }
        win.last_board_scan_time = time.monotonic()
        win._last_shop_activity_ts = 0.0
        win._last_armory_trigger_ts = 0.0
        win._last_armory_raw_sig = None
        win.detected_layout = "pvp"

        from tft_assistant.qt_ui import app as app_module
        self.enterContext(patch.object(app_module.capture, "capture_subrect",
                                       lambda *a, **k: (Image.new("RGB", (640, 120)), (1280, 720))))
        self.enterContext(patch.object(win, "_get_board_scanner", lambda catalog: scanner))
        self.enterContext(patch.object(
            app_module.threading, "Thread",
            lambda target, **kw: SimpleNamespace(start=target),
        ))
        for _ in range(5):
            win.shop_tick()
            win.drain_shop_scan()
        self.assertEqual(scanner.scan_shop_strip.call_count, 2)
        self.assertEqual(win.last_board_scan["shop_units"], [None] * 5)
        self.assertFalse(win._shop_retry)
        self.assertFalse(win._decision_pipeline.shop_retry_pending)
        self.assertEqual(win._decision_pipeline.phase, Phase.SELF_VERIFY)

    def test_uncertain_or_paused_blocks_capture_and_all_outbound_requests(self):
        from tft_assistant.qt_ui.app import QtApp

        with tempfile.TemporaryDirectory(prefix="tde-pipeline-uncertain-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
            tracker = SessionTracker(log)
            win = self._real_app(session=tracker, env={
                "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
            })
            win.jev = jev.Advisor(jev.request)
            factory = Mock()
            self.enterContext(patch.object(jev.http.client, "HTTPSConnection", factory))
            self.enterContext(patch.object(jev.debug, "record", lambda *a, **kw: None))
            champions = list(self.catalog.entities["champions"])
            scan = {
                "stage": "4-2", "level": 8, "gold": 42,
                "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0,
            }
            win.overlay_manual_show = True

            log.write_bytes(b"")
            QtApp._poll_session(win)
            self.assertTrue(tracker.uncertain and tracker.paused)
            self.assertEqual(win._decision_pipeline.phase, Phase.UNCERTAIN)
            win.last_board_scan = scan
            win.last_board_scan_time = time.monotonic()
            win.jev.observe(scan, None)
            win.update_overlay()
            win.update_overlay()
            factory.assert_not_called()
            self.assertEqual(win.jev.used, 0)
            self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
            with patch.object(win, "_start_board_scan") as started:
                win.scan_current_board(trigger="auto")
                started.assert_not_called()
            self.assertEqual(win._decision_pipeline.phase, Phase.UNCERTAIN)

            # Trusted boundary + new InGame recovers, then EndOfGameSummary enters PAUSED.
            log.write_bytes(_marker("Frontend", 26) + _marker("InGame", 30))
            QtApp._poll_session(win)
            self.assertFalse(tracker.paused)
            self.assertEqual(win.jev.used, 0)
            self.assertFalse(win._decision_pipeline.paused or win._decision_pipeline.uncertain)
            self.assertIn(win._decision_pipeline.phase, (Phase.CAPTURE, Phase.RENDER))
            with log.open("ab") as stream:
                stream.write(_marker("EndOfGameSummary", 40))
            QtApp._poll_session(win)
            self.assertTrue(tracker.paused)
            self.assertEqual(win._decision_pipeline.phase, Phase.PAUSED)
            win.last_board_scan = scan
            win.last_board_scan_time = time.monotonic()
            win.jev.observe(scan, None)
            win.overlay_manual_show = True
            win.update_overlay()
            win.update_overlay()
            factory.assert_not_called()
            self.assertEqual(win.jev.used, 0)
            self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
            with patch.object(win, "_start_board_scan") as started:
                win.scan_current_board(trigger="button")
                started.assert_not_called()
            self.assertEqual(win._decision_pipeline.phase, Phase.PAUSED)

    def test_jev_trigger_gate_runs_real_request_only_when_allowed(self):
        from tft_assistant.qt_ui.app import QtApp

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
            response.read.side_effect = lambda *a: json.dumps(conn._pending).encode()
            conn.getresponse.return_value = response
            return conn

        with tempfile.TemporaryDirectory(prefix="tde-pipeline-jev-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
            tracker = SessionTracker(log)
            win = self._real_app(session=tracker, env={
                "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct",
            })
            win.jev = jev.Advisor(jev.request)
            self.enterContext(patch.object(jev.http.client, "HTTPSConnection", factory))
            self.enterContext(patch.object(jev.debug, "record", lambda *a, **kw: None))
            champions = list(self.catalog.entities["champions"])
            scan = {
                "stage": "4-2", "level": 8, "gold": 42,
                "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
                "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0,
            }
            win.overlay_manual_show = True
            win.last_board_scan = scan
            win.last_board_scan_time = time.monotonic()
            win.jev.observe(scan, None)
            win.update_overlay()
            self.assertEqual(win._decision_pipeline.phase, Phase.RENDER)
            self.assertIn(Phase.JEV_TRIGGER, win._decision_pipeline.transitions)
            self.assertTrue(win._last_pipeline_render.jev_triggered)
            deadline = time.time() + 3
            while win.jev.results.empty() and time.time() < deadline:
                time.sleep(0.01)
            win.update_overlay()
            self.assertEqual(len(bodies), 1)
            self.assertEqual(win.jev.used, 1)
            self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
            exported = win.match_memory.export()
            self.assertTrue(any(row.get("stage") == "4-2" for row in exported["snapshots"]))

    def test_jev_off_and_domestic_mode_zero_side_effects(self):
        from tft_assistant.qt_ui.app import QtApp

        champions = list(self.catalog.entities["champions"])
        scan = {
            "stage": "4-2", "level": 8, "gold": 42,
            "roster_ids": [champions[0]], "equipped_items": [], "inventory_items": [],
            "traits": [], "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 80.0,
        }
        factory = Mock()
        self.enterContext(patch.object(jev.http.client, "HTTPSConnection", factory))
        self.enterContext(patch.object(jev.debug, "record", lambda *a, **kw: None))

        # Domestic/no-session mode with TDE_JEV=1 still has no Jev advisor or network access.
        win_domestic = self._real_app(session=None, env={"TDE_TW": "0", "TDE_JEV": "1"})
        self.assertIsNone(win_domestic.jev)
        self.assertIsNone(win_domestic.match_memory)
        win_domestic.overlay_manual_show = True
        win_domestic.last_board_scan = scan
        win_domestic.last_board_scan_time = time.monotonic()
        win_domestic.update_overlay()
        self.assertEqual(win_domestic._decision_pipeline.phase, Phase.RENDER)
        self.assertFalse(win_domestic._last_pipeline_render.jev_triggered)
        self.assertNotIn(Phase.JEV_TRIGGER, win_domestic._decision_pipeline.transitions)
        factory.assert_not_called()

        # TW active match with Jev explicitly switched off has zero outbound side effects.
        with tempfile.TemporaryDirectory(prefix="tde-pipeline-jevo-off-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
            tracker = SessionTracker(log)
            win_tw = self._real_app(session=tracker, env={"TDE_TW": "1", "TDE_JEV": "0"})
            self.assertIsNone(win_tw.jev)
            self.assertIsNone(win_tw.match_memory)
            win_tw.overlay_manual_show = True
            win_tw.last_board_scan = scan
            win_tw.last_board_scan_time = time.monotonic()
            win_tw.update_overlay()
            self.assertEqual(win_tw._decision_pipeline.phase, Phase.RENDER)
            self.assertFalse(win_tw._last_pipeline_render.jev_triggered)
            self.assertNotIn(Phase.JEV_TRIGGER, win_tw._decision_pipeline.transitions)
            factory.assert_not_called()
            self.assertEqual(QtApp._jev_runtime_enabled(win_tw), False)

    def test_capture_protection_warning_survives_real_overlay_refresh(self):
        from tft_assistant.qt_ui.app import QtApp

        win = self._real_app(session=None, env={"TDE_TW": "0", "TDE_JEV": "0"})
        original_overlay = win.overlay
        detail = _DetailStub(visible=False)
        overlay = _OverlayStub(detail)
        win.overlay = overlay
        win.shop_highlight = None
        win.overlay_manual_show = True
        win._capture_protection_failures = {
            "详情弹窗": {"widget": detail, "hidden": True, "hide_error": ""},
        }
        warning = ("警告：防截屏保护恢复失败（详情弹窗），已隐藏未受保护的悬浮窗；"
                   "请重启助手或检查系统权限。")
        win._capture_protection_warning = warning
        try:
            win.update_overlay()
            self.assertEqual(win._capture_protection_warning, warning)
            self.assertIn("详情弹窗", win._capture_protection_failures)
            self.assertTrue(any(call[0] in ("update", "update_structured")
                                for call in overlay.calls))
            render = win._last_pipeline_render
            self.assertEqual(render.phase, Phase.RENDER)
            self.assertEqual(render.warning, warning)
            self.assertTrue(render.has_capture_warning)

            detail.excluded_from_capture = True
            win.update_overlay()
            self.assertEqual(win._capture_protection_failures, {})
            self.assertEqual(win._capture_protection_warning, "")
            self.assertEqual(win._last_pipeline_render.warning, "")
            self.assertFalse(win._last_pipeline_render.has_capture_warning)
        finally:
            win.overlay = original_overlay

    def test_complete_data_tree_and_production_assets_unchanged(self):
        before = _snapshot_tree(DATA)
        before_assets = _snapshot_tree(DATA / "assets")
        before_pointer = (DATA / "current.json").read_bytes()
        pipeline = DecisionPipeline()
        pipeline.set_session_state(paused=False, uncertain=False, match_active=True)
        pipeline.begin_ocr()
        pipeline.verify_frame({"stage": "4-2", "level": 8, "gold": 42,
                               "shop_units": ["A", None, None, None, None]},
                              "auto", {}, now_ts=1.0)
        pipeline.verify_shop_ocr([None] * 5, ["A"] * 5, session_active=True)
        pipeline.begin_rule_decide()
        pipeline.decide_jev_trigger(runtime_enabled=True, should_show=True, active=True,
                                    has_match=True, live_scan_matches=True, scan_age=1.0)
        pipeline.render(rendered=True, should_show=True, jev_triggered=True,
                        warning="", payload_present=True)
        self.assertEqual(_snapshot_tree(DATA), before)
        self.assertEqual(_snapshot_tree(DATA / "assets"), before_assets)
        self.assertEqual((DATA / "current.json").read_bytes(), before_pointer)
        self.assertEqual(_snapshot_tree(DATA), self._data_before)
        self.assertEqual(_snapshot_tree(DATA / "assets"), self._assets_before)


if __name__ == "__main__":
    unittest.main()
