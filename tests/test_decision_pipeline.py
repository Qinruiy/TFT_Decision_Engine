"""Offline tests for the lightweight recognition-decision state machine pipeline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from tft_assistant import capture, jev
from tft_assistant.data import DATA, DataStore
from tft_assistant.decision_pipeline import (
    MAX_PHASE_HISTORY,
    DecisionPipeline,
    Phase,
    decide_session_change,
    is_empty_lobby_frame,
    is_new_match_transition,
    is_suspected_scout_frame,
    validate_shop_scan_result,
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


class _ControlledProxyConn:
    """Fake HTTPSConnection that can pause after proxy CONNECT/TLS before POST."""

    def __init__(self, entered, release, status=200):
        object.__setattr__(self, "_gate_entered", entered)
        object.__setattr__(self, "_gate_release", release)
        object.__setattr__(self, "_tunnelled", False)
        object.__setattr__(self, "_tls_gate_done", False)
        object.__setattr__(self, "sock", None)
        object.__setattr__(self, "request_calls", [])
        object.__setattr__(self, "closed", 0)
        object.__setattr__(self, "_pending_answer", None)
        object.__setattr__(self, "_request_body", None)
        self.host = "api.typesafe.ai"
        self.port = 7890
        self.timeout = 4
        self.source_address = None
        self._jev_uses_proxy = True
        self._tunnel_host = "api.typesafe.ai"
        self.status = status
        self._context = SimpleNamespace(
            wrap_socket=lambda sock, server_hostname=None: Mock(name="tls_sock"))
        self._create_connection = lambda *a, **k: Mock(name="tcp_sock")

    def set_tunnel(self, *args, **kwargs):
        self._tunnel_host = "api.typesafe.ai"

    def _tunnel(self):
        object.__setattr__(self, "_tunnelled", True)

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)
        if (name == "sock" and getattr(self, "_tunnelled", False)
                and not getattr(self, "_tls_gate_done", False)):
            object.__setattr__(self, "_tls_gate_done", True)
            self._gate_entered.set()
            if not self._gate_release.wait(5.0):
                raise RuntimeError("test TLS gate release timed out")

    def request(self, method, path, payload, headers):
        self.request_calls.append((method, path, payload, headers))
        body = json.loads(payload.decode("utf-8"))
        object.__setattr__(self, "_request_body", body)
        answers = {key: {"type": "choice", "choice": "c0", "confidence": 0.95}
                   for key in (body.get("questions") or {})}
        object.__setattr__(self, "_pending_answer", {"answers": answers})

    def getresponse(self):
        response = Mock(status=self.status)
        if self.status == 200:
            response.read.return_value = json.dumps(self._pending_answer or {}).encode()
        else:
            response.read.return_value = b"{}"
        return response

    def close(self):
        object.__setattr__(self, "closed", self.closed + 1)


class _HeldStatusConn:
    """Fake direct HTTPSConnection that holds the response until released."""

    def __init__(self, status):
        self.status = status
        self.source_address = None
        self.timeout = 4
        self.sock = None
        self._jev_uses_proxy = False
        self.request_sent = threading.Event()
        self.release = threading.Event()
        self.request_calls = []
        self.closed = 0
        self._answer = None

    def connect(self):
        self.sock = Mock(name="direct_tls_sock")

    def request(self, method, path, payload, headers):
        self.request_calls.append((method, path, payload, headers))
        body = json.loads(payload.decode("utf-8"))
        answers = {key: {"type": "choice", "choice": "c0", "confidence": 0.95}
                   for key in (body.get("questions") or {})}
        self._answer = {"answers": answers}
        self.request_sent.set()
        if not self.release.wait(5.0):
            raise RuntimeError("test response release timed out")

    def getresponse(self):
        response = Mock(status=self.status)
        if self.status == 200:
            response.read.return_value = json.dumps(self._answer or {}).encode()
        else:
            response.read.return_value = b"{}"
        return response

    def close(self):
        self.closed += 1



class _ControlledDirectConn:
    """Fake direct HTTPSConnection that pauses inside connect() before returning."""

    def __init__(self, entered, release, status=200):
        self._gate_entered = entered
        self._gate_release = release
        self.sock = None
        self.source_address = None
        self.timeout = 4
        self._jev_uses_proxy = False
        self.status = status
        self.connect_calls = 0
        self.request_calls = []
        self.closed = 0
        self._pending_answer = None

    def connect(self):
        self.connect_calls += 1
        self._gate_entered.set()
        if not self._gate_release.wait(5.0):
            raise RuntimeError("test direct connect gate release timed out")
        self.sock = Mock(name="direct_tls_sock")

    def request(self, method, path, payload, headers):
        self.request_calls.append((method, path, payload, headers))
        body = json.loads(payload.decode("utf-8"))
        answers = {key: {"type": "choice", "choice": "c0", "confidence": 0.95}
                   for key in (body.get("questions") or {})}
        self._pending_answer = {"answers": answers}

    def getresponse(self):
        response = Mock(status=self.status)
        if self.status == 200:
            response.read.return_value = json.dumps(self._pending_answer or {}).encode()
        else:
            response.read.return_value = b"{}"
        return response

    def close(self):
        self.closed += 1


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

    def _real_app(self, *, session=None, env=None, config_path=None):
        from tft_assistant.qt_ui import app as app_module
        from tft_assistant.qt_ui.app import QtApp

        if config_path is None:
            cfg_tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="tde-pipeline-cfg-"))
            config_path = Path(cfg_tmp) / "config" / "strategy.json"
        else:
            config_path = Path(config_path)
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
        self.enterContext(patch.object(QtApp, "_ensure_visual_assets", lambda self, catalog: None))
        self.enterContext(patch.object(QtApp, "prepare_board_scanner", lambda self: None))
        self.enterContext(patch.object(app_module.debug, "record", lambda *a, **kw: None))
        self.enterContext(patch.object(app_module.debug, "get_log", lambda: None))
        self.enterContext(patch("tft_assistant.capture.is_foreground", return_value=True))
        from PySide6.QtCore import QTimer

        class _TempConfigQtApp(QtApp):
            def _strategy_config_path(self):
                return config_path

        # Avoid lingering singleShot callbacks bound to closed windows at test exit.
        with patch.object(QTimer, "singleShot", lambda *a, **kw: None):
            win = _TempConfigQtApp(start_hotkeys=False, session=session)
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
        huge_age = pipeline.decide_jev_trigger(
            runtime_enabled=True, should_show=True, active=True, has_match=True,
            live_scan_matches=True, scan_age=10 ** 400,
        )
        self.assertFalse(huge_age.allowed)
        self.assertEqual(huge_age.reason, "scan_too_old")
        bad_age = pipeline.decide_jev_trigger(
            runtime_enabled=True, should_show=True, active=True, has_match=True,
            live_scan_matches=True, scan_age="not-a-number",
        )
        self.assertFalse(bad_age.allowed)
        self.assertEqual(bad_age.reason, "scan_too_old")
        allowed = pipeline.decide_jev_trigger(
            runtime_enabled=True, should_show=True, active=True, has_match=True,
            live_scan_matches=True, scan_age=2.0,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(pipeline.phase, Phase.JEV_TRIGGER)
        result = pipeline.render(
            rendered=True, should_show=True, jev_gate_hit=True,
            jev_dispatched=False, warning="", payload_present=True,
        )
        self.assertEqual(result.phase, Phase.RENDER)
        self.assertEqual(pipeline.phase, Phase.RENDER)
        self.assertTrue(result.jev_gate_hit)
        self.assertTrue(result.jev_triggered)
        self.assertFalse(result.jev_dispatched)
        self.assertFalse(result.has_capture_warning)
        self.assertEqual(pipeline.jev_gate_hits, 1)
        self.assertEqual(pipeline.jev_dispatches, 0)
        expected = [
            Phase.PAUSED, Phase.UNCERTAIN, Phase.CAPTURE, Phase.OCR_SCAN,
            Phase.SELF_VERIFY, Phase.RULE_DECIDE, Phase.JEV_TRIGGER, Phase.RENDER,
        ]
        indices = [pipeline.transitions.index(phase) for phase in expected]
        self.assertEqual(indices, sorted(indices))
        # Phase history is explicitly bounded for long matches.
        for _ in range(MAX_PHASE_HISTORY * 3):
            pipeline.begin_ocr()
            pipeline.begin_self_verify()
        self.assertEqual(len(pipeline.transitions), MAX_PHASE_HISTORY)
        self.assertEqual(pipeline.transitions[-1], pipeline.phase)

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
            self.assertTrue(win._last_pipeline_render.jev_gate_hit)
            self.assertTrue(win._last_pipeline_render.jev_dispatched)
            self.assertEqual(win._decision_pipeline.jev_gate_hits, 1)
            self.assertEqual(win._decision_pipeline.jev_dispatches, 1)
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

    def test_strategy_config_real_save_and_reload_with_temp_path(self):
        prod_config = DATA / "config" / "strategy.json"
        prod_before = prod_config.read_bytes() if prod_config.is_file() else None
        with tempfile.TemporaryDirectory(prefix="tde-pipeline-strategy-") as td:
            config_path = Path(td) / "config" / "strategy.json"
            win = self._real_app(session=None, env={"TDE_TW": "0", "TDE_JEV": "0"},
                                 config_path=config_path)
            self.assertEqual(win.state.comp_goal, "placement")
            target = {"id": "431005", "season": win.catalog.season, "patch": win.catalog.patch}
            win.state.comp_goal = "win"
            win.saved_target = dict(target)
            win.save_strategy()
            self.assertTrue(config_path.is_file())
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"goal": "win", "target": target})

            # A fresh real app instance reads the temp config back from disk.
            reloaded = self._real_app(session=None, env={"TDE_TW": "0", "TDE_JEV": "0"},
                                      config_path=config_path)
            self.assertEqual(reloaded.state.comp_goal, "win")
            # Fresh startup keeps the saved target unlocked, but persisted goal reloads.
            self.assertIsNone(reloaded.saved_target)
            # set_comp_goal performs a real save through the same temp path.
            reloaded.set_comp_goal("top4")
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["goal"], "top4")
            reloaded_again = self._real_app(session=None, env={"TDE_TW": "0", "TDE_JEV": "0"},
                                            config_path=config_path)
            self.assertEqual(reloaded_again.state.comp_goal, "top4")
        # Production data/config/strategy.json was never created or modified.
        if prod_before is None:
            self.assertFalse(prod_config.exists())
        else:
            self.assertEqual(prod_config.read_bytes(), prod_before)

    def test_drain_shop_scan_rejects_malformed_payloads_before_state_mutation(self):
        import numpy as np

        session = SimpleNamespace(match="fake-match", paused=False, phase="InGame",
                                  uncertain=False, poll=lambda: None)
        win = self._real_app(session=session, env={"TDE_JEV": "0", "TDE_TW": "1"})
        win.capture_generation = 9
        win.shop_scan_busy = True
        win.detected_layout = "pvp"
        board_before = {
            "stage": "3-2", "level": 7, "gold": 40,
            "shop_units": ["DA_Yone19"] * 5,
            "shop_raw": ["犽凝"] * 5,
            "shop_upgrade_ready": [False] * 5,
        }
        win.last_board_scan = json.loads(json.dumps(board_before))
        fp_sentinel = np.full((10, 80), 7, dtype=np.int16)
        win._last_shop_fingerprint = fp_sentinel
        pipeline = win._decision_pipeline
        pipeline.reset_shop_retry()
        primed = pipeline.verify_shop_ocr([None] * 5, ["DA_Yone19"] * 5, session_active=True)
        self.assertTrue(primed.retry_allowed)
        self.assertEqual(pipeline._shop_retry_attempts, 1)
        self.assertTrue(pipeline.shop_retry_pending)
        win._shop_retry = True

        gen = win.capture_generation
        units = ["DA_TwistedFate19", None, None, None, None]
        raw = ["逆命", "", "", "", ""]
        invalid_payloads = [
            123,
            "not-a-tuple",
            {"shop_units": units},
            [],
            [None] * 6,
            (None,) * 8,
            (units[:4], raw, None, 1.0, gen, None),
            ([None] * 5 + ["x"], raw, None, 1.0, gen, None),
            ("not-a-list", raw, None, 1.0, gen, None),
            ([1, None, None, None, None], raw, None, 1.0, gen, None),
            ([{"id": "DA_TwistedFate19"}, None, None, None, None], raw, None, 1.0, gen, None),
            (["", None, None, None, None], raw, None, 1.0, gen, None),
            (units, raw[:4], None, 1.0, gen, None),
            (units, raw + ["extra"], None, 1.0, gen, None),
            (units, [1, "", "", "", ""], None, 1.0, gen, None),
            (units, [{"x": 1}, "", "", "", ""], None, 1.0, gen, None),
            (units, [None, "", "", "", ""], None, 1.0, gen, None),
            (units, raw, 123, 1.0, gen, None),
            (units, raw, {"fp": 1}, 1.0, gen, None),
            (units, raw, "bad-layout", 1.0, gen, None),
            (units, raw, None, -1.0, gen, None),
            (units, raw, None, 10 ** 400, gen, None),
            (units, raw, None, "1.0", gen, None),
            (units, raw, None, float("inf"), gen, None),
            (units, raw, None, float("nan"), gen, None),
            (units, raw, SimpleNamespace(shape=(10, 80)), 1.0, gen, None),
            (units, raw, SimpleNamespace(shape=(10, 80), dtype=SimpleNamespace(kind="i")),
             1.0, gen, None),
            (units, raw, SimpleNamespace(shape=(10, 0), dtype=SimpleNamespace(kind="i")),
             1.0, gen, None),
            (units, raw, None, 1.0, "9", None),
            (units, raw, None, 1.0, True, None),
            (units, raw, None, 1.0, gen, {"error": "bad"}),
            (units, raw, None, 1.0, gen, None, [False] * 4),
            (units, raw, None, 1.0, gen, None, [1] * 5),
        ]
        for bad in invalid_payloads:
            with self.subTest(payload=repr(bad)[:60]):
                self.assertIsNone(validate_shop_scan_result(bad))
                win.shop_scan_busy = True
                win.shop_scan_results.put(bad)
                win.drain_shop_scan()
                self.assertIs(win._last_shop_fingerprint, fp_sentinel)
                self.assertEqual(win.last_board_scan, board_before)
                self.assertEqual(win.detected_layout, "pvp")
                self.assertIs(win._shop_retry, True)
                self.assertTrue(pipeline.shop_retry_pending)
                self.assertEqual(pipeline._shop_retry_attempts, 1)
                self.assertFalse(win.shop_scan_busy)

        # Valid 5-slot payload still passes validation and updates fingerprint/board.
        valid_fp = np.ones((10, 80), dtype=np.int16)
        valid = (units, raw, valid_fp, 12.0, gen, None, [False] * 5)
        validated = validate_shop_scan_result(valid)
        self.assertIsNotNone(validated)
        self.assertEqual(validated.shop_units, tuple(units))
        self.assertEqual(validated.shop_raw, tuple(raw))
        self.assertIs(validated.fingerprint, valid_fp)
        win.shop_scan_busy = True
        win.shop_scan_results.put(valid)
        win.drain_shop_scan()
        self.assertIs(win._last_shop_fingerprint, valid_fp)
        self.assertEqual(win.last_board_scan["shop_units"], units)
        self.assertNotEqual(win.last_board_scan, board_before)
        self.assertFalse(win._shop_retry)
        self.assertFalse(pipeline.shop_retry_pending)

    def test_dispatched_jev_thread_cancelled_by_pause_or_uncertain(self):
        from tft_assistant.qt_ui.app import QtApp

        for mode in ("uncertain", "paused"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory(prefix=f"tde-pipeline-{mode}-") as td:
                    log = Path(td) / "TFT.log"
                    log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
                    tracker = SessionTracker(log)
                    win = self._real_app(session=tracker, env={
                        "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                        "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct",
                    })
                    entered = threading.Event()
                    release = threading.Event()

                    def gated_send(body):
                        entered.set()
                        if not release.wait(5.0):
                            raise RuntimeError("test release gate timed out")
                        return jev.request(body)

                    win.jev = jev.Advisor(gated_send)
                    factory = Mock()
                    self.enterContext(patch.object(jev.http.client, "HTTPSConnection", factory))
                    champions = list(self.catalog.entities["champions"])
                    scan = {
                        "stage": "4-2", "level": 8, "gold": 42,
                        "roster_ids": [champions[0]], "equipped_items": [],
                        "inventory_items": [], "traits": [], "recap_units": [],
                        "shop_units": [None] * 5, "elapsed_ms": 80.0,
                    }
                    win.overlay_manual_show = True
                    win.last_board_scan = scan
                    win.last_board_scan_time = time.monotonic()
                    win.jev.observe(scan, None)
                    win.update_overlay()
                    self.assertTrue(entered.wait(3.0), "worker thread did not reach request gate")
                    self.assertEqual(win.jev.used, 1)
                    self.assertIsNotNone(win.jev.pending)

                    if mode == "uncertain":
                        log.write_bytes(b"")
                    else:
                        with log.open("ab") as stream:
                            stream.write(_marker("EndOfGameSummary", 40))
                    QtApp._poll_session(win)
                    self.assertTrue(tracker.paused)
                    if mode == "uncertain":
                        self.assertTrue(win._decision_pipeline.uncertain)
                        self.assertEqual(win._decision_pipeline.phase, Phase.UNCERTAIN)
                    else:
                        self.assertFalse(win._decision_pipeline.uncertain)
                        self.assertTrue(win._decision_pipeline.paused)
                        self.assertEqual(win._decision_pipeline.phase, Phase.PAUSED)
                    # The queued overlay refresh during pause must not adopt any old tip.
                    win.overlay_manual_show = True
                    win.update_overlay()
                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                    self.assertIsNone(win.jev.visible)

                    release.set()
                    deadline = time.time() + 3.0
                    while win.jev.results.empty() and time.time() < deadline:
                        time.sleep(0.01)
                    self.assertFalse(win.jev.results.empty())
                    win.jev._drain(time.monotonic())
                    self.assertIsNone(win.jev.pending)
                    self.assertEqual(win.jev.used, 0)
                    self.assertEqual(win.jev.sent, set())
                    self.assertEqual(win.jev.next_call, 0)
                    self.assertIsNone(win.jev.visible)
                    factory.assert_not_called()
                    win.overlay_manual_show = True
                    win.update_overlay()
                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))

    def test_jev_gate_hit_distinct_from_actual_dispatch_and_budget(self):
        with tempfile.TemporaryDirectory(prefix="tde-pipeline-gate-") as td:
            log = Path(td) / "TFT.log"
            log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
            tracker = SessionTracker(log)
            win = self._real_app(session=tracker, env={
                "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct",
            })
            win.jev = jev.Advisor(jev.request)
            win.jev.used = 24  # hard-cap exhausted: gate may hit but no dispatch occurs
            factory = Mock()
            self.enterContext(patch.object(jev.http.client, "HTTPSConnection", factory))
            champions = list(self.catalog.entities["champions"])
            scan = {
                "stage": "4-2", "level": 8, "gold": 42,
                "roster_ids": [champions[0]], "equipped_items": [],
                "inventory_items": [], "traits": [], "recap_units": [],
                "shop_units": [None] * 5, "elapsed_ms": 80.0,
            }
            win.overlay_manual_show = True
            win.last_board_scan = scan
            win.last_board_scan_time = time.monotonic()
            win.jev.observe(scan, None)
            win.update_overlay()
            render = win._last_pipeline_render
            self.assertTrue(render.jev_gate_hit)
            self.assertTrue(render.jev_triggered)
            self.assertFalse(render.jev_dispatched)
            self.assertEqual(win.jev.used, 24)
            self.assertEqual(win._decision_pipeline.jev_gate_hits, 1)
            self.assertEqual(win._decision_pipeline.jev_dispatches, 0)
            factory.assert_not_called()
            self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))

    def test_handshake_pause_or_block_aborts_before_post_and_closes_connection(self):
        from tft_assistant.qt_ui.app import QtApp

        for trigger in ("pause", "blocked"):
            with self.subTest(trigger=trigger):
                with tempfile.TemporaryDirectory(prefix=f"tde-handshake-{trigger}-") as td:
                    log = Path(td) / "TFT.log"
                    log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
                    tracker = SessionTracker(log)
                    win = self._real_app(session=tracker, env={
                        "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                        "TYPESAFE_API_KEY": "test",
                        "TYPESAFE_API_PROXY": "http://localhost:7890",
                    })
                    win.jev = jev.Advisor(jev.request)
                    entered = threading.Event()
                    release = threading.Event()
                    conn = _ControlledProxyConn(entered, release, status=200)
                    factory = Mock(return_value=conn)
                    champions = list(self.catalog.entities["champions"])
                    scan = {
                        "stage": "4-2", "level": 8, "gold": 42,
                        "roster_ids": [champions[0]], "equipped_items": [],
                        "inventory_items": [], "traits": [], "recap_units": [],
                        "shop_units": [None] * 5, "elapsed_ms": 80.0,
                    }
                    try:
                        with patch.object(jev.http.client, "HTTPSConnection", factory), \
                             patch.object(jev.debug, "record", lambda *a, **kw: None):
                            win.overlay_manual_show = True
                            win.last_board_scan = scan
                            win.last_board_scan_time = time.monotonic()
                            win.jev.observe(scan, None)
                            win.update_overlay()
                            self.assertTrue(entered.wait(3.0), "did not reach post-TLS gate")
                            self.assertEqual(win.jev.used, 1)
                            self.assertTrue(win.jev.last_dispatched)
                            self.assertEqual(conn.request_calls, [])
                            self.assertEqual(conn.closed, 0)
                            if trigger == "pause":
                                with log.open("ab") as stream:
                                    stream.write(_marker("EndOfGameSummary", 20))
                                QtApp._poll_session(win)
                                self.assertTrue(tracker.paused)
                                self.assertTrue(win.jev.suspended)
                            else:
                                win.jev.blocked = True
                                win.jev.visible = None
                            release.set()
                            deadline = time.time() + 3.0
                            while win.jev.results.empty() and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertFalse(win.jev.results.empty())
                            win.jev._drain(time.monotonic())
                            self.assertEqual(conn.request_calls, [])
                            self.assertEqual(conn.closed, 1)
                            self.assertEqual(factory.call_count, 1)
                            self.assertEqual(win.jev.used, 0)
                            self.assertEqual(win.jev.sent, set())
                            self.assertIsNone(win.jev.pending)
                            self.assertIsNone(win.jev.visible)
                            win.overlay_manual_show = True
                            win.update_overlay()
                            self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                    finally:
                        release.set()
                        self._close_app(win)

    def test_old_match_blocked_result_vs_new_success_both_orders(self):
        from tft_assistant.qt_ui.app import QtApp

        for status in (401, 403, 451):
            for order in ("old_first", "success_first"):
                with self.subTest(status=status, order=order):
                    with tempfile.TemporaryDirectory(prefix="tde-blocked-order-") as td:
                        log = Path(td) / "TFT.log"
                        log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
                        tracker = SessionTracker(log)
                        win = self._real_app(session=tracker, env={
                            "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                            "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct",
                        })
                        win.jev = jev.Advisor(jev.request)
                        statuses = iter((status, 200))
                        conns = []

                        def factory(*args, **kwargs):
                            conn = _HeldStatusConn(next(statuses))
                            conns.append(conn)
                            return conn

                        champions = list(self.catalog.entities["champions"])
                        scan_a = {
                            "stage": "4-2", "level": 8, "gold": 42,
                            "roster_ids": [champions[0]], "equipped_items": [],
                            "inventory_items": [], "traits": [], "recap_units": [],
                            "shop_units": [None] * 5, "elapsed_ms": 80.0,
                        }
                        scan_b = {
                            "stage": "5-1", "level": 8, "gold": 42,
                            "roster_ids": [champions[2], champions[3]], "equipped_items": [],
                            "inventory_items": [], "traits": [], "recap_units": [],
                            "shop_units": [None] * 5, "elapsed_ms": 80.0,
                        }
                        try:
                            with patch.object(jev.http.client, "HTTPSConnection", factory), \
                                 patch.object(jev.debug, "record", lambda *a, **kw: None):
                                win.overlay_manual_show = True
                                win.last_board_scan = scan_a
                                win.last_board_scan_time = time.monotonic()
                                win.jev.observe(scan_a, None)
                                win.update_overlay()
                                self.assertEqual(len(conns), 1)
                                self.assertTrue(conns[0].request_sent.wait(3.0))
                                self.assertEqual(win.jev.used, 1)

                                # New match B starts while old-match response is still in flight.
                                with log.open("ab") as stream:
                                    stream.write(_marker("EndOfGameSummary", 20)
                                                 + _marker("Frontend", 26)
                                                 + _marker("InGame", 32))
                                QtApp._poll_session(win)
                                self.assertFalse(tracker.paused)
                                self.assertEqual(win.jev.used, 0)
                                win.last_board_scan = scan_b
                                win.last_board_scan_time = time.monotonic()
                                win.jev.observe(scan_b, None)
                                win.overlay_manual_show = True
                                win.update_overlay()
                                self.assertEqual(len(conns), 2)
                                self.assertTrue(conns[1].request_sent.wait(3.0))
                                self.assertTrue(win.jev.last_dispatched)
                                self.assertEqual(win.jev.used, 1)

                                if order == "old_first":
                                    conns[0].release.set()
                                    deadline = time.time() + 3.0
                                    while win.jev.results.qsize() < 1 and time.time() < deadline:
                                        time.sleep(0.01)
                                    conns[1].release.set()
                                    deadline = time.time() + 3.0
                                    while win.jev.results.qsize() < 2 and time.time() < deadline:
                                        time.sleep(0.01)
                                    self.assertEqual(win.jev.results.qsize(), 2)
                                    win.overlay_manual_show = True
                                    win.update_overlay()
                                    self.assertTrue(win.jev.blocked)
                                    self.assertIsNone(win.jev.visible)
                                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                                    tips = [w for w in win.overlay.findChildren(type(win.overlay.hud_label))
                                            if w.text().startswith("Jev ·")]
                                    self.assertEqual(tips, [])
                                else:
                                    conns[1].release.set()
                                    deadline = time.time() + 3.0
                                    while win.jev.results.qsize() < 1 and time.time() < deadline:
                                        time.sleep(0.01)
                                    win.overlay_manual_show = True
                                    win.update_overlay()
                                    self.assertFalse(win.jev.blocked)
                                    self.assertTrue((win.overlay._last_payload or {}).get("jev_tip"))
                                    conns[0].release.set()
                                    deadline = time.time() + 3.0
                                    while win.jev.results.qsize() < 1 and time.time() < deadline:
                                        time.sleep(0.01)
                                    win.overlay_manual_show = True
                                    win.update_overlay()
                                    self.assertTrue(win.jev.blocked)
                                    self.assertIsNone(win.jev.visible)
                                    self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                                    tips = [w for w in win.overlay.findChildren(type(win.overlay.hud_label))
                                            if w.text().startswith("Jev ·")]
                                    self.assertEqual(tips, [])
                                self.assertEqual([len(c.request_calls) for c in conns], [1, 1])
                                self.assertEqual([c.closed for c in conns], [1, 1])
                                self.assertEqual(win.jev.used, 1)
                        finally:
                            for c in conns:
                                c.release.set()
                            self._close_app(win)

    def test_quick_recovery_refund_does_not_overwrite_new_task_state(self):
        champions = list(self.catalog.entities["champions"])
        aug_ids = list(self.catalog.entities["augments"])[:3]
        env = {
            "QT_QPA_PLATFORM": "offscreen", "TDE_TW": "1",
            "TDE_JEV_VISION": "0", "TYPESAFE_API_KEY": "test",
            "TYPESAFE_API_PROXY": "http://localhost:7890",
        }
        for mode in ("augment", "normal"):
            with self.subTest(mode=mode):
                entered_a = threading.Event()
                release_a = threading.Event()
                conns = []

                def factory(*args, **kwargs):
                    idx = len(conns)
                    if idx == 0:
                        conn = _ControlledProxyConn(entered_a, release_a, status=200)
                    else:
                        release_b = threading.Event()
                        release_b.set()
                        conn = _ControlledProxyConn(threading.Event(), release_b, status=200)
                    conns.append(conn)
                    return conn

                scan_a = {
                    "stage": "4-2", "level": 8, "gold": 42,
                    "roster_ids": [champions[0]], "equipped_items": [],
                    "inventory_items": [], "traits": [], "recap_units": [],
                    "shop_units": [None] * 5, "elapsed_ms": 80.0,
                }
                try:
                    with patch.dict(os.environ, env), \
                         patch.object(jev.http.client, "HTTPSConnection", factory), \
                         patch.object(jev.debug, "record", lambda *a, **kw: None):
                        catalog = DataStore().load()
                        advisor = jev.Advisor(jev.request)
                        advisor.advise(scan_a, {"mode": "locked"}, catalog, [],
                                       "placement", None, now=10.0)
                        self.assertTrue(advisor.last_dispatched)
                        self.assertEqual(advisor.used, 1)
                        key_a = next(iter(advisor.sent))
                        self.assertTrue(entered_a.wait(3.0), "task A did not reach post-TLS gate")
                        advisor.suspend("paused")
                        self.assertTrue(advisor.suspended)
                        self.assertEqual(advisor.used, 1)
                        advisor.resume()
                        self.assertFalse(advisor.suspended)

                        if mode == "augment":
                            scan_b = {
                                "stage": "5-1", "level": 8, "gold": 42,
                                "roster_ids": [champions[1]], "equipped_items": [],
                                "inventory_items": [], "traits": [], "recap_units": [],
                                "shop_units": [None] * 5, "elapsed_ms": 80.0,
                            }
                            advisor.advise(scan_b, {"mode": "augments",
                                                    "items": [{"id": x} for x in aug_ids]},
                                           catalog, [], "win", None, now=100.0)
                            self.assertTrue(advisor.last_dispatched)
                            self.assertEqual(advisor.used, 2)
                            self.assertEqual(advisor.augment_calls.get("5-1"), 1)
                            self.assertEqual(advisor.backoff, 102.0)
                            deadline = time.time() + 3.0
                            while advisor.results.qsize() < 1 and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertEqual(advisor.results.qsize(), 1)
                            key_b = next(iter(advisor.sent - {key_a}))
                            release_a.set()
                            deadline = time.time() + 3.0
                            while advisor.results.qsize() < 2 and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertEqual(advisor.results.qsize(), 2)
                            self.assertEqual(advisor.used, 1)
                            self.assertEqual(advisor.sent, {key_b})
                            self.assertEqual(advisor.augment_calls.get("5-1"), 1)
                            self.assertEqual(advisor.backoff, 102.0)
                            self.assertEqual(advisor.next_call, 0)
                        else:
                            scan_b = {
                                "stage": "5-1", "level": 8, "gold": 42,
                                "roster_ids": [champions[0], champions[1]],
                                "equipped_items": [], "inventory_items": [],
                                "traits": [], "recap_units": [],
                                "shop_units": [None] * 5, "elapsed_ms": 80.0,
                            }
                            advisor.advise(scan_b, {"mode": "locked"}, catalog, [],
                                           "placement", None, now=200.0)
                            self.assertTrue(advisor.last_dispatched)
                            self.assertEqual(advisor.used, 2)
                            self.assertEqual(advisor.next_call, 240.0)
                            self.assertEqual(advisor.backoff, 202.0)
                            event_b = advisor.last_event
                            key_b = next(iter(advisor.sent - {key_a}))
                            deadline = time.time() + 3.0
                            while advisor.results.qsize() < 1 and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertEqual(advisor.results.qsize(), 1)
                            release_a.set()
                            deadline = time.time() + 3.0
                            while advisor.results.qsize() < 2 and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertEqual(advisor.results.qsize(), 2)
                            self.assertEqual(advisor.used, 1)
                            self.assertEqual(advisor.sent, {key_b})
                            self.assertEqual(advisor.next_call, 240.0)
                            self.assertEqual(advisor.backoff, 202.0)
                            self.assertEqual(advisor.last_event, event_b)
                            self.assertEqual(advisor.augment_calls, {})
                        self.assertEqual(conns[0].closed, 1)
                        self.assertEqual(conns[0].request_calls, [])
                        self.assertEqual(len(conns[1].request_calls), 1)
                        self.assertEqual(conns[1].closed, 1)
                finally:
                    release_a.set()
                    for conn in conns:
                        if hasattr(conn, "_gate_release"):
                            conn._gate_release.set()

    def test_direct_connect_handshake_pause_match_change_or_blocked_aborts_before_post(self):
        from tft_assistant.qt_ui.app import QtApp

        for scenario in ("pause", "match_change", "blocked"):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory(prefix=f"tde-direct-{scenario}-") as td:
                    log = Path(td) / "TFT.log"
                    log.write_bytes(_marker("Frontend", 5) + _marker("InGame", 10))
                    tracker = SessionTracker(log)
                    win = self._real_app(session=tracker, env={
                        "TDE_TW": "1", "TDE_JEV": "1", "TDE_JEV_VISION": "0",
                        "TYPESAFE_API_KEY": "test", "TYPESAFE_API_PROXY": "direct",
                    })
                    win.jev = jev.Advisor(jev.request)
                    entered = threading.Event()
                    release = threading.Event()
                    conn = _ControlledDirectConn(entered, release, status=200)
                    factory = Mock(return_value=conn)
                    champions = list(self.catalog.entities["champions"])
                    scan = {
                        "stage": "4-2", "level": 8, "gold": 42,
                        "roster_ids": [champions[0]], "equipped_items": [],
                        "inventory_items": [], "traits": [], "recap_units": [],
                        "shop_units": [None] * 5, "elapsed_ms": 80.0,
                    }
                    try:
                        with patch.object(jev.http.client, "HTTPSConnection", factory), \
                             patch.object(jev.debug, "record", lambda *a, **kw: None):
                            win.overlay_manual_show = True
                            win.last_board_scan = scan
                            win.last_board_scan_time = time.monotonic()
                            win.jev.observe(scan, None)
                            win.update_overlay()
                            self.assertTrue(entered.wait(3.0), "direct connect() did not block")
                            self.assertEqual(conn.connect_calls, 1)
                            self.assertEqual(factory.call_count, 1)
                            self.assertEqual(win.jev.used, 1)
                            self.assertTrue(win.jev.last_dispatched)
                            self.assertEqual(conn.request_calls, [])
                            self.assertEqual(conn.closed, 0)

                            if scenario == "pause":
                                with log.open("ab") as stream:
                                    stream.write(_marker("EndOfGameSummary", 20))
                                QtApp._poll_session(win)
                                self.assertTrue(tracker.paused)
                                self.assertTrue(win.jev.suspended)
                            elif scenario == "match_change":
                                with log.open("ab") as stream:
                                    stream.write(_marker("EndOfGameSummary", 20)
                                                 + _marker("Frontend", 26)
                                                 + _marker("InGame", 32))
                                QtApp._poll_session(win)
                                self.assertFalse(tracker.paused)
                                self.assertEqual(win.jev.used, 0)
                                self.assertIsNone(win.jev.visible)
                            else:
                                win.jev.blocked = True
                                win.jev.visible = None
                            release.set()
                            deadline = time.time() + 3.0
                            while win.jev.results.empty() and time.time() < deadline:
                                time.sleep(0.01)
                            self.assertFalse(win.jev.results.empty())
                            win.jev._drain(time.monotonic())
                            self.assertEqual(conn.connect_calls, 1)
                            self.assertEqual(conn.request_calls, [])
                            self.assertEqual(conn.closed, 1)
                            self.assertEqual(factory.call_count, 1)
                            self.assertEqual(win.jev.used, 0)
                            self.assertEqual(win.jev.sent, set())
                            self.assertIsNone(win.jev.pending)
                            self.assertIsNone(win.jev.visible)
                            win.overlay_manual_show = True
                            win.update_overlay()
                            self.assertFalse((win.overlay._last_payload or {}).get("jev_tip"))
                            tips = [w for w in win.overlay.findChildren(type(win.overlay.hud_label))
                                    if w.text().startswith("Jev ·")]
                            self.assertEqual(tips, [])
                            if scenario == "blocked":
                                self.assertEqual(
                                    win.jev.advise(scan, {"mode": "locked"}, self.catalog,
                                                   [], "placement", None, now=time.monotonic()),
                                    "")
                                self.assertEqual(conn.request_calls, [])
                    finally:
                        release.set()
                        self._close_app(win)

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
