"""Main PySide6 application shell for Scheme B (曜石毛玻璃)."""
from collections import Counter
from contextvars import copy_context
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
import traceback

from PIL import Image
import numpy as np
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QCursor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QMainWindow, QProgressBar, QVBoxLayout, QWidget,
)
from .localized import QLabel, QPushButton
from ..tw_text import ui_text

from .. import APP_VERSION, RELEASES_URL, capture, check_latest_release, diagnostics as debug
from ..jev import Advisor, shop_crop
from ..augment_pillar import augment_icon_directory, fetch_augment_icons, missing_augment_icons, offered_matches
from ..board_directions import BoardScanStabilizer, DirectionStabilizer, recommend_directions
from ..board_scanner import FastBoardScanner
from ..calibration import load_calibration
from ..comp_library import CompLibrary
from ..custom_comps import clone_from_existing_comp, delete_custom_comp, upsert_custom_comp
from ..daily_update import DailyCompUpdater
from ..data import DATA, DataStore, atomic_json
from ..decision_pipeline import (
    DecisionPipeline, Phase, capture_failure_hidden as _pipeline_capture_failure_hidden,
    capture_failure_unresolved as _pipeline_capture_failure_unresolved,
    decide_scan_interval, is_empty_lobby_frame as _is_empty_lobby_frame,
    is_new_match_transition, is_suspected_scout_frame as _is_suspected_scout_frame,
    jev_runtime_enabled as _pipeline_jev_runtime_enabled,
    parse_stage_tuple as _parse_stage_tuple,
    summarize_capture_protection_failures as _pipeline_summarize_capture_protection_failures,
    sync_jev_match_memory, validate_shop_scan_result,
)
from ..hotkeys import CaptureHotkey, load_hotkey_config
from ..lookup import compare_augments, find_comp
from ..match_memory import MatchMemory
from ..match_timeline import MatchTimeline
from ..model_api import ModelSettings
from ..models import GameState
from ..overlay_model import (
    DEFAULT_OVERLAY_PREFS, active_pool_ids, build_overlay_payload,
    load_comp_pool, load_overlay_prefs, save_comp_pool, save_overlay_prefs,
)
from ..recap import RecapRecognizer
from ..single_instance import SingleInstanceGuard, activate_existing_window
from ..unit_identity import fetch_portraits, reference_directory
from ..visual_attributes import ItemIcons, base_item_id, fetch_items, has_enemy_healthbars, item_directory
from .calibration_dialog import QtCalibrationDialog
from .custom_comp_editor import QtCustomCompEditorDialog
from .dialogs import (
    QtAugmentHelperDialog, QtChangelogDialog, QtCompDetailDialog, QtCompPoolDialog,
    QtDiagnosticsDialog, QtQuickAddAugmentDialog, QtSettingsDialog, QtTimelineDialog,
    QtUpdateDialog, QtWelcomeGuideDialog,
)
from .overlay import QtAdviceOverlay
from .quick_lookup import QUICK_LOOKUP_TITLE, QtQuickLookupOverlay, QtQuickLookupPanel
from .s19_tools import QtS19ToolsDialog
from .shop_highlight import QtShopHighlightOverlay
from .theme import (
    APP_QSS, BG_HEX, FG_SOFT_HEX, GOLD_BRIGHT_HEX, GOLD_HEX,
    MUTED_HEX, SURFACE_HEX, app_icon, apply_dark_titlebar,
    apply_overlay_capture_visibility, brand_pixmap,
    qfont, set_overlay_allow_capture, set_windows_app_id,
)
from .widgets import PillToggle


ASSISTANT_TITLES = (ui_text("云顶决策助手"), ui_text("云顶即时建议"), QUICK_LOOKUP_TITLE)


_AUGMENT_SCAN_STAGES = frozenset({"1-4", "2-1", "2-2", "3-1", "3-2", "3-3", "4-1", "4-2", "4-3"})
_PENDING_AUG_CONFIRM_WINDOW_S = 120.0


def _pending_age(pending, now=None):
    """Return seconds since a valid pending-pick timestamp, or None when the timestamp is invalid."""
    if not isinstance(pending, dict):
        return None
    closed_at = pending.get("closed_at")
    if isinstance(closed_at, bool) or not isinstance(closed_at, (int, float)):
        return None
    try:
        closed_value = float(closed_at)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(closed_value) or closed_value < 0:
        return None
    clock_value = time.monotonic() if now is None else now
    if isinstance(clock_value, bool) or not isinstance(clock_value, (int, float)):
        return None
    try:
        clock = float(clock_value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(clock):
        return None
    age = clock - closed_value
    if not math.isfinite(age) or age < 0:
        return None
    return age


def _pending_confirmation_choices(pending, *, active_session=False, now=None):
    """Return offered candidate ids while an unresolved augment pick may still be confirmed."""
    if not isinstance(pending, dict):
        return ()
    if not active_session:
        age = _pending_age(pending, now)
        if age is None or age > _PENDING_AUG_CONFIRM_WINDOW_S:
            return ()
    return tuple(c for c in (pending.get("choices") or ()) if c)


def _augment_session_frozen(session):
    return bool(isinstance(session, dict) and (session.get("exited") or session.get("frozen")))


def _pipeline_for(app):
    """Return the app's DecisionPipeline, creating/caching one for test doubles."""
    data = getattr(app, "__dict__", None)
    pipe = data.get("_decision_pipeline") if isinstance(data, dict) else None
    if isinstance(pipe, DecisionPipeline):
        return pipe
    pipe = DecisionPipeline()
    if isinstance(data, dict):
        data["_decision_pipeline"] = pipe
    return pipe


def _apply_jev_session_gate(jev, *, paused, uncertain):
    """Suspend/resume pending Jev work when the session enters paused/uncertain."""
    if jev is None:
        return
    if paused or uncertain:
        suspend = getattr(jev, "suspend", None)
        if callable(suspend):
            suspend("uncertain" if uncertain else "paused")
    else:
        resume = getattr(jev, "resume", None)
        if callable(resume):
            resume()


class QtApp(QMainWindow):
    """Main PySide6 window hosting Frosted Obsidian Glass quick lookup & in-game overlay."""

    def __init__(self, resume=None, auto_capture=False, *, start_hotkeys=True, session=None):
        super().__init__()
        self.setWindowTitle(ui_text("云顶决策助手 · TDE") + (" · 台服" if os.getenv('TDE_TW') == '1' else ""))
        self.setWindowIcon(app_icon())
        self.resize(1280, 840)
        self.setMinimumSize(1060, 680)
        self.setStyleSheet(f"QMainWindow {{ background-color: {BG_HEX}; }}")

        self.store = DataStore()
        self.catalog = None
        self.ranking_catalog = None
        self.saved_target = None
        self.state = GameState()
        self.decisions = []
        self.owned_augments = []
        self._aug_round_burst_until = 0.0
        self._aug_burst_stage = None
        self.unlocked_champions = set()
        self.gwen_salvage_encounter = False
        self.excluded_comps = set()
        self.comp_pool = load_comp_pool()
        self.timeline = MatchTimeline()

        prefs = load_overlay_prefs()
        self.overlay_prefs = dict(prefs)
        self.overlay_force_list = False
        self.overlay_opacity = prefs["opacity"]
        self.shop_highlight_enabled = prefs["shop_highlight"]
        self.shop_sound_enabled = prefs["shop_sound"]
        self.recording_mode = bool(prefs.get("recording_mode", False))
        set_overlay_allow_capture(self.recording_mode)
        self.overlay_enabled = True
        self.overlay_manual_show = False
        self.auto_board_scan = bool(prefs.get("auto_board_scan", True))
        self.hotkey_config = load_hotkey_config()
        self._start_hotkeys = start_hotkeys
        self.closed = False
        self.busy = False
        self.capture_inflight = False
        self.game_frames = capture.GameFrames()
        self.session = session
        self.jev = Advisor.configured() if session is not None else None
        self.match_memory = None
        if self.jev is not None:
            self.match_memory = MatchMemory()
            self.match_memory.begin_match()
        self._decision_pipeline = DecisionPipeline()
        if session is not None:
            session.poll()
            self._decision_pipeline.set_session_state(
                paused=bool(getattr(session, 'paused', False)),
                uncertain=bool(getattr(session, 'uncertain', False)),
                match_active=bool(getattr(session, 'match', None)),
            )
            debug.record('session.phase', phase=session.phase, paused=session.paused)
        self._shop_retry = False
        self.capture_generation = 0

        self.recap_recognizer = None
        self.item_icons = None
        self.board_scanner = None
        self.board_scanner_warming = False
        self.board_scan_busy = False
        self.board_scan_results = queue.Queue()
        self.shop_scan_busy = False
        self.shop_scan_results = queue.Queue()
        self.aug_reroll_busy = False
        self.aug_reroll_results = queue.Queue()
        self._pillar_results = queue.SimpleQueue()
        self._pillar_busy = False
        self._next_pillar_check = 0.0
        self._last_shop_fingerprint = None
        self._last_shop_activity_ts = 0.0
        self._last_armory_trigger_ts = 0.0
        self._pvp_confirmed_count = 0
        self.detected_layout = "pvp"
        self.last_board_scan = None
        self.last_board_scan_time = 0.0
        self.last_board_direction_top = None
        self.last_direction_result = None
        self.last_direction_sig = None
        self._capture_protection_warning = ""
        self._capture_protection_failures = {}
        self.scan_stabilizer = BoardScanStabilizer(
            remember_rageblade=session is not None, roster_ttl=150 if session else 0,
        )
        self.direction_stabilizer = DirectionStabilizer()
        self.last_augment_comparison = None
        self._active_aug_session = None
        self._last_auto_aug_round = None
        self._pending_aug_pick = None
        self._pillar_confirm_votes = {}
        self._augment_view_exited_stage = None
        self._augment_view_exit_version = 0
        self._augment_session_generation = 0
        self._user_removed_augments = set()
        self._recent_modal_choices = set()
        self._match_peak_stage = None
        self._match_peak_level = None
        self.stage1_bought_counts = {}
        self._prev_stage1_shop = None
        self._stage1_counted_slots = {}
        # Full-match instant 2-star / 3-star inference (shop buy counter + external board copies + manual click)
        self.match_bought_counts = {}
        self.external_unit_copies = {}
        self.inferred_unit_stars = {}
        self.manual_unit_stars = {}
        self._prev_match_shop = None
        self._prev_match_upgrade_slots = [False] * 5
        self._match_counted_slots = {}
        self.manual_owned_items = Counter()
        self.manual_ignored_items = set()
        self._empty_scan_streak = 0
        self._saw_lobby_gap = False
        self._pending_new_match_streak = 0
        self._pending_new_hwnd = False
        self._last_game_hwnd = None
        self._pending_scout_ts = 0.0
        self.last_auto_board_attempt = 0.0
        self._last_window_refresh = 0.0

        self.comp_updater = DailyCompUpdater(self.store)
        self.comp_update_results = queue.Queue()
        self.comp_update_running = False
        self.asset_sync_results = queue.Queue()
        self.asset_sync_running = False
        self.release_check_results = queue.Queue()
        self._latest_release_url = RELEASES_URL
        self._latest_release_info = None
        self._update_dialog = None
        self.windows = []
        self.augment_dialog = None
        self.s19_tools_dialog = None
        self.active_collab_units = []
        self.active_collab_group_id = None
        self.collab_shop_highlight = False

        try:
            strategy_config = json.loads(self._strategy_config_path().read_text(encoding="utf-8"))
            saved_goal = strategy_config.get("goal", "placement")
            self.saved_target = strategy_config.get("target")
            self.state.comp_goal = saved_goal if saved_goal in ("placement", "win", "top4") else "placement"
        except (OSError, ValueError, AttributeError):
            pass

        try:
            self.settings = ModelSettings.load()
        except (OSError, ValueError):
            self.settings = ModelSettings()

        recorder = debug.get_log()
        if recorder:
            try:
                recorder.save_images = json.loads((DATA / "debug_settings.json").read_text(encoding="utf-8")).get("save_images") is True
            except (OSError, ValueError, AttributeError):
                pass

        self._build_ui()
        apply_dark_titlebar(self)
        self.refresh_windows()

        self.hotkey = CaptureHotkey(bindings=self.hotkey_config) if start_hotkeys else None
        self._apply_hotkey_labels()
        try:
            self.set_catalog(self.store.load())
        except (OSError, ValueError, KeyError) as error:
            self.set_status("本地数据未就绪，请点击顶部「数据设置」加载赛季数据：" + str(error))

        if resume and self.catalog:
            try:
                state = GameState.from_dict(json.loads(Path(resume).read_text(encoding="utf-8")))
                self.catalog.validate_state(state)
                state.comp_goal = self.state.comp_goal
                self.state = state
            except (OSError, ValueError, KeyError):
                debug.record("state.resume_failed")
        elif self.catalog:
            self._restore_active_match_state()

        self.overlay = self._create_overlay()
        self.shop_highlight = QtShopHighlightOverlay()

        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(50)
        self._drain_timer.timeout.connect(self.drain)
        self._drain_timer.start()

        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(1000)
        self._auto_timer.timeout.connect(self.auto_tick)
        self._auto_timer.start()

        self._shop_timer = QTimer(self)
        self._shop_timer.setInterval(100)
        self._shop_timer.timeout.connect(self.shop_tick)
        self._shop_timer.start()

        self._aug_cursor_timer = QTimer(self)
        self._aug_cursor_timer.setInterval(12 if session is not None else 30)
        self._aug_cursor_timer.timeout.connect(self._poll_augment_cursor)
        self._aug_cursor_timer.start()

        self._update_timer = QTimer(self)
        self._update_timer.setInterval(60000)
        self._update_timer.timeout.connect(self.comp_update_tick)
        self._update_timer.start()

        QTimer.singleShot(800, self.prepare_board_scanner)
        QTimer.singleShot(2000, self.comp_update_tick)
        if start_hotkeys and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            QTimer.singleShot(1100, self._maybe_show_welcome)
            QTimer.singleShot(3500, self._start_release_check)
        debug.record("strategy.ui_started", version=APP_VERSION, comp_goal=self.state.comp_goal,
                     hotkeys=self.hotkey_config)

    def _build_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # Header Bar
        header_frame = QFrame()
        header_frame.setStyleSheet(
            f"QFrame {{ background-color: {SURFACE_HEX}; border-bottom: 1px solid rgba(229, 197, 122, 0.22); }}"
        )
        hl = QHBoxLayout(header_frame)
        hl.setContentsMargins(18, 10, 18, 10)
        hl.setSpacing(8)

        logo_pix = brand_pixmap(28)
        if logo_pix:
            logo_lbl = QLabel()
            logo_lbl.setPixmap(logo_pix)
            logo_lbl.setFixedSize(28, 28)
            hl.addWidget(logo_lbl)

        brand = QLabel("云顶决策助手" if logo_pix else "◆  云顶决策助手")
        brand.setFont(qfont(14, True))
        brand.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hl.addWidget(brand)

        self.version_log_btn = QPushButton(f"TDE v{APP_VERSION} · 更新日志")
        self.version_log_btn.setProperty("variant", "ghost")
        self.version_log_btn.setToolTip("查看各版本更新日志（本地内置，无需访问 GitHub）")
        self.version_log_btn.setStyleSheet(
            f"color: {MUTED_HEX}; font-size: 11px; padding: 3px 8px; border-radius: 7px;"
        )
        self.version_log_btn.clicked.connect(lambda: self.open_changelog_dialog())
        hl.addWidget(self.version_log_btn)

        self.update_badge_btn = QPushButton("")
        self.update_badge_btn.setProperty("variant", "gold")
        self.update_badge_btn.setToolTip("点击查看新版详情并一键在线升级")
        self.update_badge_btn.clicked.connect(lambda: self.open_update_dialog(self._latest_release_info))
        self.update_badge_btn.hide()
        hl.addWidget(self.update_badge_btn)
        hl.addStretch(1)

        self.overlay_toggle = PillToggle("小建议悬浮窗 (F7)")
        self.overlay_toggle.setChecked(True)
        self.overlay_toggle.toggled.connect(self.overlay_toggled)
        hl.addWidget(self.overlay_toggle)

        self.opacity_button = QPushButton(f"透明 {int(round(self.overlay_opacity * 100))}%")
        self.opacity_button.setProperty("variant", "ghost")
        self.opacity_button.clicked.connect(self.cycle_overlay_opacity)
        hl.addWidget(self.opacity_button)

        s19_btn = QPushButton("S19工具箱")
        s19_btn.setProperty("variant", "gold")
        s19_btn.setToolTip("史密奇 9 羁绊 / 琴女合奏 / 32 解锁表 / 神器·光明·成装双源榜 / 纹章转阵模拟器")
        s19_btn.clicked.connect(lambda: self.show_s19_tools("artifacts"))
        hl.addWidget(s19_btn)

        self.pool_button = QPushButton("推荐池")
        self.pool_button.setToolTip("自由调整盘面推荐池（只从你挑好的常用阵容中推荐）")
        self.pool_button.clicked.connect(self.show_comp_pool)
        hl.addWidget(self.pool_button)

        custom_btn = QPushButton("自建阵容")
        custom_btn.setToolTip("像金铲铲一样自由摆 4×7 蜂巢站位、配装并填写运营笔记")
        custom_btn.clicked.connect(lambda: self.show_custom_comp_editor())
        hl.addWidget(custom_btn)

        timeline_btn = QPushButton("本局复盘")
        timeline_btn.clicked.connect(self.show_timeline)
        hl.addWidget(timeline_btn)

        aug_btn = QPushButton("海克斯自查")
        aug_btn.clicked.connect(self.show_augment_helper)
        hl.addWidget(aug_btn)

        set_btn = QPushButton("设置")
        set_btn.clicked.connect(self.show_settings)
        hl.addWidget(set_btn)

        log_btn = QPushButton("日志")
        log_btn.setProperty("variant", "ghost")
        log_btn.clicked.connect(self.show_diagnostics)
        hl.addWidget(log_btn)
        main_lay.addWidget(header_frame)

        # Startup Comp-Pool Tip Banner (visible whenever full 100+ comp pool is active; auto-hides once configured)
        self._pool_tip_dismissed = False
        self.pool_tip_bar = QFrame()
        self.pool_tip_bar.setStyleSheet(
            "QFrame { background-color: rgba(229, 197, 122, 0.10); "
            "border-bottom: 1px solid rgba(229, 197, 122, 0.28); }"
        )
        ptl = QHBoxLayout(self.pool_tip_bar)
        ptl.setContentsMargins(16, 6, 16, 6)
        ptl.setSpacing(10)
        pt_lbl = QLabel("提示：建议先将常用阵容设置到「推荐池」，否则全量榜单参与推荐可能会过于杂乱。")
        pt_lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11.5px; font-weight: 600;")
        pt_lbl.setWordWrap(True)
        ptl.addWidget(pt_lbl, 1)
        pt_btn = QPushButton("立即设置推荐池")
        pt_btn.setProperty("variant", "gold")
        pt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        pt_btn.clicked.connect(self.show_comp_pool)
        ptl.addWidget(pt_btn)
        pt_close = QPushButton("×")
        pt_close.setProperty("variant", "ghost")
        pt_close.setFixedWidth(28)
        pt_close.setToolTip("本次暂不提示")
        pt_close.clicked.connect(self._dismiss_pool_tip)
        ptl.addWidget(pt_close)
        main_lay.addWidget(self.pool_tip_bar)
        self.pool_tip_bar.setVisible(not bool(self.comp_pool.get("enabled")))

        # Center Quick Lookup Panel
        self._panel_actions = dict(
            request_update=lambda: self.update_comp_rankings(manual=True),
            select_target=self.set_target_comp,
            get_target=lambda: self.state.target_comp,
            open_library=self.show_comp_library,
            open_augments=self.show_augment_helper,
            open_s19_tools=self.show_s19_tools,
            on_scan_game=lambda: self.scan_current_board(trigger="button"),
            on_scan_image=self.scan_board_image,
            on_toggle_auto_scan=self.auto_board_scan_changed,
            on_clear_scan=self.clear_board_scan,
            get_owned_augments=lambda: list(self.owned_augments),
            on_pick_augment=self.record_owned_augment,
            on_clear_augments=self.clear_owned_augments,
            get_excluded_comps=lambda: list(self.excluded_comps),
            on_exclude_comp=self.toggle_exclude_comp,
            on_clear_excluded=self.clear_excluded_comps,
            on_copy_code=self.copy_team_code,
            get_allowed_comps=self._active_allowed_comps,
            get_comp_pool=lambda: dict(self.comp_pool),
            on_toggle_pool_comp=self.toggle_pool_comp,
            on_open_pool=self.show_comp_pool,
            on_new_custom_comp=lambda: self.show_custom_comp_editor(),
            on_edit_custom_comp=self.show_custom_comp_editor,
            on_clone_to_custom=self.clone_comp_to_editor,
            on_delete_custom_comp=self._delete_custom_comp,
            on_goal_changed=self.set_comp_goal,
            initial_goal=self.state.comp_goal,
        )
        self.quick_lookup = QtQuickLookupPanel(self.ranking_catalog, **self._panel_actions)
        main_lay.addWidget(self.quick_lookup, 1)
        self.quick_lookup_overlay = QtQuickLookupOverlay(self.ranking_catalog, **self._panel_actions)
        self.quick_lookup.set_auto_scan_checked(self.auto_board_scan)
        self.quick_lookup_overlay.panel.set_auto_scan_checked(self.auto_board_scan)

        # Footer Bar
        footer_frame = QFrame()
        footer_frame.setStyleSheet(
            f"QFrame {{ background-color: {SURFACE_HEX}; border-top: 1px solid rgba(229, 197, 122, 0.20); }}"
        )
        fl = QHBoxLayout(footer_frame)
        fl.setContentsMargins(16, 7, 16, 7)
        fl.setSpacing(8)

        wl = QLabel("游戏窗口")
        wl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 12px; font-weight: 700;")
        fl.addWidget(wl)

        self.window_picker = QComboBox()
        self.window_picker.setFixedWidth(240)
        fl.addWidget(self.window_picker)

        ref_btn = QPushButton("刷新")
        ref_btn.setProperty("variant", "ghost")
        ref_btn.clicked.connect(self.refresh_windows)
        fl.addWidget(ref_btn)

        self.progress = QProgressBar()
        self.progress.setFixedWidth(68)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        fl.addWidget(self.progress)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 12px;")
        fl.addWidget(self.status_label, 1)

        new_btn = QPushButton("新对局")
        new_btn.setProperty("variant", "ghost")
        new_btn.clicked.connect(self.new_state)
        fl.addWidget(new_btn)
        main_lay.addWidget(footer_frame)

    def _apply_hotkey_labels(self):
        cap = self.hotkey_config.get("capture", "F8")
        ql = self.hotkey_config.get("quick_lookup", "F7")
        self.overlay_toggle.setText(f"小建议悬浮窗 ({ql})")
        self.quick_lookup.set_hotkey_labels(cap)
        self.quick_lookup_overlay.panel.set_hotkey_labels(cap)
        self.set_status(f"按 {ql} 显/隐小建议悬浮窗 · 按 {cap} 扫描当前盘面")

    def reload_hotkeys(self, cfg):
        self.hotkey_config = dict(cfg)
        if self.hotkey is not None:
            self.hotkey.close()
            self.hotkey = None
        if self._start_hotkeys and not self.closed:
            self.hotkey = CaptureHotkey(bindings=self.hotkey_config)
        self._apply_hotkey_labels()
        debug.record("hotkey.reloaded", hotkeys=self.hotkey_config)

    def pause_hotkeys(self):
        if self.hotkey is not None:
            self.hotkey.close()
            self.hotkey = None

    def resume_hotkeys(self):
        if self._start_hotkeys and self.hotkey is None and not self.closed:
            self.hotkey = CaptureHotkey(bindings=self.hotkey_config)

    def set_status(self, text):
        self.status_label.setText(text)

    def _set_busy_bar(self, active):
        self.progress.setRange(0, 0 if active else 1)
        self.progress.setValue(0)
        if getattr(self, "overlay", None):
            self.overlay.set_refreshing(bool(active))

    def _create_overlay(self):
        return QtAdviceOverlay(
            self._close_overlay,
            on_lock_comp=self.set_overlay_lock_comp,
            on_pick_augment=self.record_owned_augment,
            on_toggle_list=self.set_overlay_force_list,
            on_exclude_comp=self.toggle_exclude_comp,
            on_clear_excluded=self.clear_excluded_comps,
            on_copy_code=self.copy_team_code,
            on_open_s19_tools=lambda: self.show_s19_tools("smeech"),
            on_exit_augment=self.exit_augment_view,
            on_reset_initial=self.reset_overlay_to_initial,
            on_refresh=lambda: self.scan_current_board(trigger="overlay"),
            on_toggle_owned_item=self.toggle_manual_item,
            on_adjust_stage1_bought=self.adjust_stage1_bought,
            on_switch_auto_augment=self.switch_auto_augment,
            on_dismiss_pending_aug=self.dismiss_pending_aug_pick,
            on_add_augment=self.open_manual_augment_picker,
            on_toggle_unit_star=self.toggle_manual_unit_star,
        )

    def set_catalog(self, catalog):
        self.catalog = catalog
        self.ranking_catalog = catalog
        self.recap_recognizer = None
        self.item_icons = None
        self.board_scanner = None
        if self.state.season != catalog.season or self.state.patch != catalog.patch:
            saved_goal = self.state.comp_goal if self.state.comp_goal in ("placement", "win", "top4") else "placement"
            self.state = GameState(season=catalog.season, patch=catalog.patch)
            self.state.comp_goal = saved_goal
        if self.state.target_comp and not find_comp(catalog, self.state.target_comp):
            self.state.target_comp = None
        # Do not auto-relock a previous match's saved target on fresh startup; keep every new session unlocked.
        self.saved_target = None
        self.state.catalog_snapshot = catalog.snapshot
        debug.record("catalog.loaded", season=catalog.season, patch=catalog.patch, snapshot=catalog.snapshot)
        self.quick_lookup.replace_catalog(catalog)
        self.quick_lookup_overlay.replace_catalog(catalog)
        self.comp_pool = load_comp_pool(season=catalog.season)
        self._refresh_pool_button()
        self.set_update_status(self.comp_updater.describe(catalog))
        self._ensure_visual_assets(catalog)

    def _ensure_visual_assets(self, catalog):
        """On fresh installs without cached icons, fetch Data Dragon portraits & item icons in background."""
        if not catalog or self.asset_sync_running or self.closed:
            return
        try:
            p_dir = reference_directory(catalog)
            i_dir = item_directory(catalog)
            a_dir = augment_icon_directory(catalog)
            need_portraits = not p_dir.is_dir() or len(list(p_dir.glob("*.png"))) < 20
            need_items = not i_dir.is_dir() or len(list(i_dir.glob("*.png"))) < 20
            need_augments = missing_augment_icons(catalog, a_dir)
        except Exception:
            return
        if not need_portraits and not need_items and not need_augments:
            return
        self.asset_sync_running = True
        self.set_status("正在后台缓存英雄头像、装备与海克斯图标，请稍候…")
        context = copy_context()

        def run():
            try:
                if need_portraits:
                    fetch_portraits(catalog)
                if need_items:
                    fetch_items(catalog)
                if need_augments:
                    fetch_augment_icons(catalog)
                self.asset_sync_results.put((catalog.snapshot, None))
            except Exception as err:
                self.asset_sync_results.put((catalog.snapshot, str(err)))

        threading.Thread(target=lambda: context.run(run), name="assets.bootstrap", daemon=True).start()

    def drain_asset_sync(self):
        try:
            snap, error = self.asset_sync_results.get_nowait()
        except queue.Empty:
            return
        self.asset_sync_running = False
        if error:
            debug.record("assets.bootstrap_failed", error=error)
            return
        if self.closed or not self.catalog or self.catalog.snapshot != snap:
            return
        self.item_icons = None
        self.recap_recognizer = None
        self.board_scanner = None
        self.quick_lookup.icon_cache.snapshot = None
        self.quick_lookup.replace_catalog(self.catalog)
        if self.overlay:
            self.overlay.icon_cache.snapshot = None
        self.set_status("英雄头像与装备图标已缓存完成。")
        debug.record("assets.bootstrap_ready", snapshot=snap)

    def set_update_status(self, text):
        self.quick_lookup.set_update_status(text)
        self.quick_lookup_overlay.panel.set_update_status(text)

    def _strategy_config_path(self) -> Path:
        return DATA / "config/strategy.json"

    def save_strategy(self):
        atomic_json(self._strategy_config_path(), {"goal": self.state.comp_goal, "target": self.saved_target})

    def set_comp_goal(self, goal):
        """Switch and persist comp recommendation sorting preference (win / top4 / placement)."""
        if goal not in ("win", "top4", "placement"):
            return
        self.state.comp_goal = goal
        self.save_strategy()
        self.quick_lookup.set_goal(goal, render=True)
        self.quick_lookup_overlay.panel.set_goal(goal, render=True)
        self.last_direction_sig = None
        if self.last_board_scan and (self.ranking_catalog or self.catalog):
            cat = self.ranking_catalog or self.catalog
            raw_src = self.quick_lookup.source()
            src = raw_src if raw_src in ("metatft", "academy") else "metatft"
            allowed = self._active_allowed_comps(src)
            eff_scan = self._with_manual_overrides(self.last_board_scan)
            raw_rec = recommend_directions(
                eff_scan, cat, source=src, goal=goal, limit=3,
                owned_augments=self.owned_augments, excluded_comps=self.excluded_comps,
                allowed_comps=allowed,
            )
            self.direction_stabilizer.reset()
            self.last_direction_result = self.direction_stabilizer.apply(
                raw_rec, source=src, goal=goal, excluded_comps=self.excluded_comps,
                allowed_comps=allowed,
            )
            self.last_direction_sig = (
                src, goal, tuple(self.owned_augments), tuple(sorted(self.excluded_comps)),
                tuple(sorted(allowed or ())),
                tuple(self.last_board_scan.get("shop_units") or ()),
                tuple(sorted(self.manual_owned_items.items())),
                tuple(sorted(self.manual_ignored_items)),
            )
        self.update_overlay()
        lbl = {"win": "吃鸡优先", "top4": "前四优先", "placement": "均衡排序"}[goal]
        self.set_status(f"已切换阵容排序偏好：{lbl}（盘面推荐与悬浮窗已同步并自动保存）。")
        debug.record("strategy.goal_changed", goal=goal)

    def _active_match_state_path(self) -> Path:
        return DATA / "active_match_state.json"

    def _save_active_match_state(self):
        """Persist active-match owned augments, unlocked champions & encounter so mid-match restarts keep context."""
        try:
            p = self._active_match_state_path()
            # Never let headless offscreen unit tests overwrite the user's real active_match_state.json
            if os.environ.get("QT_QPA_PLATFORM") == "offscreen" and p.resolve() == (DATA / "active_match_state.json").resolve():
                return
            if ((getattr(self, "session", None) is not None and not self.session.match)
                    or (not self.owned_augments and not self.unlocked_champions
                        and not getattr(self, "gwen_salvage_encounter", False))):
                if p.exists():
                    p.unlink()
                return
            atomic_json(p, {
                "season": self.catalog.season if self.catalog else None,
                "session_start": self.session.match if self.session else None,
                "owned_augments": list(self.owned_augments),
                "unlocked_champions": sorted(self.unlocked_champions),
                "gwen_salvage_encounter": bool(self.gwen_salvage_encounter),
                "stage": (self.last_board_scan or {}).get("stage"),
                "updated_at": time.time(),
            })
        except OSError:
            pass

    def _restore_active_match_state(self):
        """Restore owned augments & unlocked champions if TDE was restarted within 45 minutes during the same match."""
        if not self.catalog or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        try:
            p = self._active_match_state_path()
            if not p.is_file():
                return
            payload = json.loads(p.read_text(encoding="utf-8"))
            if self.session is not None and (not self.session.match or payload.get('session_start') != self.session.match):
                debug.record('session.restore_skipped', reason='unconfirmed_or_different_match')
                return
            if payload.get("season") != self.catalog.season:
                return
            age = time.time() - float(payload.get("updated_at") or 0.0)
            if age < 0 or age > 45 * 60:
                return
            valid_augs = (self.catalog.entities.get("augments") or {})
            restored = [aid for aid in (payload.get("owned_augments") or ()) if aid in valid_augs][:4]
            if restored:
                self.owned_augments = restored
                self.state.augments = list(restored)
                debug.record("augment.restored_after_restart", owned=restored, age_s=round(age, 1))
            valid_champs = (self.catalog.entities.get("champions") or {})
            restored_ulk = {uid for uid in (payload.get("unlocked_champions") or ()) if uid in valid_champs}
            if restored_ulk:
                self.unlocked_champions.update(restored_ulk)
            if payload.get("gwen_salvage_encounter"):
                self.gwen_salvage_encounter = True
            saved_stage = _parse_stage_tuple(payload.get("stage"))
            if saved_stage is not None:
                self._match_peak_stage = saved_stage
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _persist_overlay_flags(self):
        prefs = load_overlay_prefs()
        prefs.update(self.overlay_prefs)
        prefs["opacity"] = self.overlay_opacity
        prefs["shop_highlight"] = self.shop_highlight_enabled
        prefs["shop_sound"] = self.shop_sound_enabled
        prefs["auto_board_scan"] = self.auto_board_scan
        prefs["recording_mode"] = self.recording_mode
        self.overlay_prefs = save_overlay_prefs(prefs)

    def _capture_failures(self):
        failures = getattr(self, "_capture_protection_failures", None)
        if not isinstance(failures, dict):
            failures = {}
            setattr(self, "_capture_protection_failures", failures)
        return failures

    def _widget_visible(self, widget):
        try:
            if hasattr(widget, "isVisible"):
                return bool(widget.isVisible())
            return bool(getattr(widget, "visible", False))
        except Exception:
            return True

    def _hide_unprotected_overlay(self, widget):
        """Hide a floating window whose protection failed; return an error string when hiding fails."""
        try:
            if widget is self.overlay and hasattr(widget, "hide_overlay"):
                widget.hide_overlay()
            elif hasattr(widget, "hide_popup"):
                widget.hide_popup()
            elif hasattr(widget, "hide"):
                widget.hide()
            still_visible = self._widget_visible(widget)
            if hasattr(widget, "visible"):
                widget.visible = still_visible
            if still_visible:
                debug.record("overlay.protection_hide_failed", error="StillVisible",
                             message="window remained visible after hide")
                return "窗口隐藏后仍可见（isVisible=True）"
        except Exception as exc:
            debug.record("overlay.protection_hide_failed", error=type(exc).__name__, message=str(exc))
            return f"{type(exc).__name__}: {exc}"
        return None

    def _set_capture_protection_warning(self, message: str):
        self._capture_protection_warning = message or ""

    def _record_capture_failure(self, label, widget, hidden, hide_error=""):
        self._capture_failures()[label] = {
            "widget": widget,
            "hidden": bool(hidden),
            "hide_error": hide_error or "",
        }

    def _capture_failure_unresolved(self, entry):
        return _pipeline_capture_failure_unresolved(entry)

    def _capture_failure_hidden(self, entry):
        return _pipeline_capture_failure_hidden(entry, self._widget_visible)

    def _summarize_capture_protection_failures(self, failures):
        return _pipeline_summarize_capture_protection_failures(
            failures, is_hidden=self._capture_failure_hidden)

    def _refresh_capture_protection_summary(self, *, announce=False, success_message=None,
                                            clear_message=None, recording_mode=False):
        """Prune recovered windows and regenerate the single source-of-truth warning."""
        failures = self._capture_failures()
        for label in list(failures):
            if not self._capture_failure_unresolved(failures[label]):
                failures.pop(label, None)
        if recording_mode:
            return ""
        if not failures:
            had_warning = bool(getattr(self, "_capture_protection_warning", ""))
            self._set_capture_protection_warning("")
            if announce:
                if success_message is not None:
                    self.set_status(success_message)
                elif had_warning and clear_message is not None:
                    self.set_status(clear_message)
            return ""
        warning = self._summarize_capture_protection_failures(failures)
        self._set_capture_protection_warning(warning)
        if announce:
            self.set_status(warning)
        return warning

    def set_recording_mode(self, enabled):
        self.recording_mode = bool(enabled)
        self.overlay_prefs["recording_mode"] = self.recording_mode
        set_overlay_allow_capture(self.recording_mode)
        targets = []
        if self.overlay:
            targets.append(("悬浮窗", self.overlay))
            detail_popup = getattr(self.overlay, "detail_popup", None)
            if detail_popup is not None:
                targets.append(("详情弹窗", detail_popup))
        if self.shop_highlight:
            targets.append(("商店高亮框", self.shop_highlight))
        failed = []
        hide_failed = []
        failures = self._capture_failures()
        for label, widget in targets:
            if not apply_overlay_capture_visibility(widget, self.recording_mode):
                failed.append(label)
                if not self.recording_mode:
                    error = self._hide_unprotected_overlay(widget)
                    self._record_capture_failure(label, widget, error is None, error or "")
                    if error:
                        hide_failed.append(f"{label}（{error}）")
            elif not self.recording_mode:
                failures.pop(label, None)
        self._persist_overlay_flags()
        if self.recording_mode:
            failures.clear()
            if failed:
                warning = "已开启「录屏演示模式」，但部分窗口切换可捕获状态失败：" + "、".join(failed) + "。"
                self._set_capture_protection_warning(warning)
            else:
                warning = "已开启「录屏演示模式」：OBS / 录屏软件与截图工具现在可直接捕获悬浮窗、详情弹窗与商店高亮框。"
                self._set_capture_protection_warning("")
            self.set_status(warning)
            debug.record("overlay.recording_mode_changed", enabled=self.recording_mode, failed=failed,
                         hide_failed=hide_failed)
            return
        if failed:
            debug.record("overlay.capture_protection_restore_failed", failed=failed, hide_failed=hide_failed)
        else:
            failures.clear()
        self._refresh_capture_protection_summary(
            announce=True,
            success_message="已关闭「录屏演示模式」：悬浮窗已恢复防截屏隐藏（WDA_EXCLUDEFROMCAPTURE）。",
        )
        debug.record("overlay.recording_mode_changed", enabled=self.recording_mode, failed=failed,
                     hide_failed=hide_failed)

    def set_overlay_pref(self, key, enabled):
        val = bool(enabled)
        if key == "shop_highlight":
            self.set_shop_highlight(val)
            return
        if key == "shop_sound":
            self.set_shop_sound(val)
            return
        if key == "auto_board_scan":
            self.auto_board_scan_changed(val)
            return
        if key == "recording_mode":
            self.set_recording_mode(val)
            return
        self.overlay_prefs[key] = val
        self._last_shop_fingerprint = None
        self._persist_overlay_flags()
        self.update_overlay()
        debug.record("prefs.toggled", key=key, enabled=val)

    def reset_overlay_prefs(self):
        for k, v in DEFAULT_OVERLAY_PREFS.items():
            if k in ("x", "y", "opacity", "collapsed", "welcome_seen"):
                continue
            self.overlay_prefs[k] = v
        self.shop_highlight_enabled = bool(DEFAULT_OVERLAY_PREFS["shop_highlight"])
        self.shop_sound_enabled = bool(DEFAULT_OVERLAY_PREFS["shop_sound"])
        self.set_recording_mode(bool(DEFAULT_OVERLAY_PREFS["recording_mode"]))
        self.auto_board_scan_changed(bool(DEFAULT_OVERLAY_PREFS["auto_board_scan"]))
        self._last_shop_fingerprint = None
        self._persist_overlay_flags()
        self.update_overlay()
        warning = getattr(self, "_capture_protection_warning", "")
        self.set_status(warning or "已恢复全部商店高亮与提醒开关为默认设置。")

    def set_shop_highlight(self, enabled):
        self.shop_highlight_enabled = bool(enabled)
        self.overlay_prefs["shop_highlight"] = self.shop_highlight_enabled
        self._last_shop_fingerprint = None
        self._persist_overlay_flags()
        self.update_overlay()
        self.set_status("已开启商店底部核心卡穿透高亮框。" if enabled else "已关闭商店底部高亮框。")

    def set_shop_sound(self, enabled):
        self.shop_sound_enabled = bool(enabled)
        self.overlay_prefs["shop_sound"] = self.shop_sound_enabled
        self._persist_overlay_flags()
        self.set_status("已开启刷到核心卡轻提示音。" if enabled else "已关闭商店提示音。")

    def reset_overlay_position(self):
        if self.overlay:
            self.overlay.reset_position()
        self.set_status("已重置悬浮窗位置回棋盘右上角（右侧预留详情弹窗区）并保存。")

    def copy_team_code(self, code, name=""):
        QApplication.clipboard().setText(code)
        self.set_status(f"已复制「{name}」小队规划器阵容码（切回游戏 Ctrl+V 直接导入）。")
        debug.record("team_planner.copied", name=name, code=code)

    def set_target_comp(self, identifier):
        catalog = self.ranking_catalog or self.catalog
        comp = find_comp(catalog, identifier) if (catalog and identifier) else None
        if identifier and not comp:
            self.set_status("该阵容已不在当前资料中，请刷新阵容列表。")
            return
        self.state.target_comp = str(identifier) if comp else None
        self._last_shop_fingerprint = None
        if self.state.target_comp:
            self.excluded_comps.discard(self.state.target_comp)
        self.saved_target = {"id": str(identifier), "season": catalog.season, "patch": catalog.patch} if comp else None
        self.save_strategy()
        self.quick_lookup.refresh_target()
        self.quick_lookup_overlay.panel.refresh_target()
        # Re-evaluate active augment comparison immediately when user locks/switches/unlocks target comp
        if isinstance(self.last_board_scan, dict) and self.last_board_scan.get("augment_choices") and catalog:
            stage = self.last_board_scan.get("stage")
            active_target = self._active_augment_target(catalog, scan=self.last_board_scan)
            comp_res = compare_augments(
                catalog, self.last_board_scan["augment_choices"], stage, active_target,
                bridge_academy=True, scan=self.last_board_scan, owned_augments=self.owned_augments,
                allowed_comps=self._active_allowed_comps(),
            )
            self.last_board_scan["augment_comparison"] = comp_res
            self.last_augment_comparison = comp_res
            self.quick_lookup.apply_board_scan(self.last_board_scan)
            self.quick_lookup_overlay.apply_board_scan(self.last_board_scan)
        if self.augment_dialog and self.augment_dialog.isVisible():
            self.augment_dialog.set_target(self.state.target_comp)
        self.set_status("目标阵容：" + (comp["name"] + " · 悬浮窗已切换锁阵专注模式" if comp else "保持灵活（Top 3 推荐）"))
        debug.record("strategy.target_selected", comp_id=identifier, season=catalog.season if catalog else None)
        self.update_overlay()

    def set_overlay_lock_comp(self, comp_id):
        self.overlay_force_list = False
        self.set_target_comp(comp_id)

    def set_overlay_force_list(self, flag):
        self.overlay_force_list = bool(flag)
        self.update_overlay()

    def toggle_exclude_comp(self, comp_id):
        cid = str(comp_id or "")
        if not cid:
            return
        catalog = self.ranking_catalog or self.catalog
        comp = find_comp(catalog, cid) if catalog else None
        name = comp["name"] if comp else cid
        if cid in self.excluded_comps:
            self.excluded_comps.remove(cid)
            memory = getattr(self, 'match_memory', None)
            if isinstance(memory, MatchMemory):
                memory.reinstate_comp(cid)
            self.set_status(f"已恢复阵容「{name}」参与推荐。")
        else:
            self.excluded_comps.add(cid)
            if self.state.target_comp == cid:
                self.set_target_comp(None)
            self.set_status(f"已标记「{name}」有同行并排除，已自动重排最优转阵备选。")
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        debug.record("comp.excluded_updated", excluded=sorted(self.excluded_comps))

    def clear_excluded_comps(self):
        memory = getattr(self, 'match_memory', None)
        if isinstance(memory, MatchMemory):
            for cid in list(self.excluded_comps):
                memory.reinstate_comp(cid)
        self.excluded_comps.clear()
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        self.set_status("已恢复全部被排除的同行阵容。")
        debug.record("comp.excluded_updated", excluded=[])

    def _active_allowed_comps(self, source=None):
        src = source or (self.quick_lookup.source() if hasattr(self, "quick_lookup") else "metatft")
        return active_pool_ids(self.comp_pool, src, self.ranking_catalog or self.catalog)

    def _dismiss_pool_tip(self):
        self._pool_tip_dismissed = True
        if hasattr(self, "pool_tip_bar"):
            self.pool_tip_bar.hide()

    def _refresh_pool_button(self):
        if not hasattr(self, "pool_button"):
            return
        enabled = bool(self.comp_pool.get("enabled"))
        mt_cnt = len(self.comp_pool.get("metatft") or ())
        ac_cnt = len(self.comp_pool.get("academy") or ())
        cu_cnt = len(self.comp_pool.get("custom") or ())
        total = mt_cnt + ac_cnt + cu_cnt
        if enabled and total > 0:
            self.pool_button.setText(f"推荐池 ({total})")
            self.pool_button.setProperty("variant", "gold")
        else:
            self.pool_button.setText("推荐池")
            self.pool_button.setProperty("variant", "")
        self.pool_button.style().unpolish(self.pool_button)
        self.pool_button.style().polish(self.pool_button)
        if hasattr(self, "pool_tip_bar"):
            self.pool_tip_bar.setVisible((not enabled) and (not getattr(self, "_pool_tip_dismissed", False)))

    def apply_comp_pool(self, pool):
        self.comp_pool = save_comp_pool(pool)
        self.last_direction_result = None
        self.last_direction_sig = None
        self.direction_stabilizer.reset()
        self._refresh_pool_button()
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        if self.comp_pool.get("enabled"):
            mt_n = len(self.comp_pool.get("metatft") or ())
            ac_n = len(self.comp_pool.get("academy") or ())
            cu_n = len(self.comp_pool.get("custom") or ())
            self.set_status(f"自定义推荐池已生效（MetaTFT {mt_n} 套 · 专家榜 {ac_n} 套 · 自建 {cu_n} 套）。")
        else:
            self.set_status("已切换回全量推荐池（从全部榜单自动推荐）。")
        debug.record("comp_pool.updated", enabled=self.comp_pool.get("enabled"),
                     metatft=len(self.comp_pool.get("metatft") or ()),
                     academy=len(self.comp_pool.get("academy") or ()),
                     custom=len(self.comp_pool.get("custom") or ()))

    def show_comp_pool(self):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            self.set_status("请先加载当前赛季资料。")
            return
        QtCompPoolDialog(
            catalog, self.comp_pool,
            initial_source=self.quick_lookup.source(),
            on_save=self.apply_comp_pool,
            parent=self,
        ).exec()

    def show_custom_comp_editor(self, comp_data=None):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            self.set_status("请先加载当前赛季资料。")
            return
        QtCustomCompEditorDialog(
            catalog,
            comp_data=comp_data,
            on_save=self._save_custom_comp,
            on_delete=self._delete_custom_comp,
            on_copy_code=self.copy_team_code,
            parent=self,
        ).exec()

    def clone_comp_to_editor(self, comp_id, source="auto"):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            return
        draft = clone_from_existing_comp(catalog, comp_id, source=source)
        self.show_custom_comp_editor(draft)

    def _refresh_custom_views(self, select_id=None, switch_to_custom=False):
        if switch_to_custom:
            self.quick_lookup.source_switch.set_value("custom", emit=False)
            self.quick_lookup.library = CompLibrary(self.ranking_catalog or self.catalog, "custom")
        elif self.quick_lookup.source() == "custom" and (self.ranking_catalog or self.catalog):
            self.quick_lookup.library = CompLibrary(self.ranking_catalog or self.catalog, "custom")
        if select_id:
            self.quick_lookup.selected_id = str(select_id)
        self.quick_lookup.render_list(keep_selection=True)
        if self.quick_lookup_overlay.panel.source() == "custom" and (self.ranking_catalog or self.catalog):
            self.quick_lookup_overlay.panel.library = CompLibrary(self.ranking_catalog or self.catalog, "custom")
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()

    def _save_custom_comp(self, entry, lock_after=False):
        catalog = self.ranking_catalog or self.catalog
        saved = upsert_custom_comp(entry, catalog=catalog)
        self._refresh_custom_views(select_id=saved["id"], switch_to_custom=True)
        if lock_after:
            self.set_overlay_lock_comp(saved["id"])
            self.set_status(f"已保存自建阵容「{saved['name']}」并锁定为当前目标（商店高亮与详情已同步）。")
        else:
            self.set_status(f"已保存自建阵容「{saved['name']}」（可在「我的阵容」中查看或一键锁阵）。")
        debug.record("custom_comp.saved", comp_id=saved["id"], name=saved["name"], units=len(saved["units"]), lock=lock_after)

    def _delete_custom_comp(self, comp_id):
        cid = str(comp_id or "")
        if not cid:
            return
        if delete_custom_comp(cid):
            if self.state.target_comp == cid:
                self.set_target_comp(None)
            cur_custom = list(self.comp_pool.get("custom") or ())
            if cid in cur_custom:
                cur_custom = [x for x in cur_custom if x != cid]
                self.comp_pool = save_comp_pool({**self.comp_pool, "custom": cur_custom})
                self._refresh_pool_button()
            self._refresh_custom_views(switch_to_custom=False)
            self.set_status("已删除该自建阵容。")
            debug.record("custom_comp.deleted", comp_id=cid)

    def toggle_pool_comp(self, comp_id, source=None):
        cid = str(comp_id or "")
        if not cid:
            return
        raw_src = source or self.quick_lookup.source()
        if cid.startswith("custom:") or raw_src == "custom":
            src = "custom"
        elif raw_src == "academy":
            src = "academy"
        else:
            src = "metatft"
        catalog = self.ranking_catalog or self.catalog
        comp = find_comp(catalog, cid) if catalog else None
        name = comp["name"] if comp else cid
        updated = {
            "enabled": bool(self.comp_pool.get("enabled")),
            "season": catalog.season if catalog else self.comp_pool.get("season"),
            "metatft": list(self.comp_pool.get("metatft") or ()),
            "academy": list(self.comp_pool.get("academy") or ()),
            "custom": list(self.comp_pool.get("custom") or ()),
        }
        bucket = updated[src]
        if cid in bucket:
            bucket.remove(cid)
            action_msg = f"已将「{name}」移出自定义推荐池。"
        else:
            bucket.append(cid)
            updated["enabled"] = True
            action_msg = f"已将「{name}」加入自定义推荐池并自动启用（当前 {len(bucket)} 套）。"
        self.apply_comp_pool(updated)
        self.set_status(action_msg)

    def set_overlay_opacity(self, opacity):
        self.overlay_opacity = round(min(1.0, max(0.65, float(opacity))), 2)
        if self.overlay:
            self.overlay.set_opacity(self.overlay_opacity)
        self.opacity_button.setText(f"透明 {int(round(self.overlay_opacity * 100))}%")

    def cycle_overlay_opacity(self):
        steps = (0.94, 0.85, 0.76, 1.0)
        cur = self.overlay.opacity if self.overlay else self.overlay_opacity
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - cur))
        nxt = steps[(idx + 1) % len(steps)]
        self.set_overlay_opacity(nxt)
        self.set_status(f"已调整悬浮窗透明度为 {int(round(nxt * 100))}%（自动保存）。")

    def open_manual_augment_picker(self):
        """Open a quick searchable picker to manually add a missing owned augment."""
        catalog = self.ranking_catalog or self.catalog
        if not catalog or self.closed:
            return
        dlg = QtQuickAddAugmentDialog(
            catalog,
            owned_ids=self.owned_augments,
            on_pick=self.record_owned_augment,
            parent=self,
        )
        dlg.exec()

    def record_owned_augment(self, aug_id, unlocks_comp_id=None):
        catalog = self.ranking_catalog or self.catalog
        if not aug_id or not catalog:
            return
        if aug_id in self.owned_augments:
            self.owned_augments.remove(aug_id)
            self._user_removed_augments.add(aug_id)
            msg = f"已取消海克斯记录：{catalog.name(aug_id)}"
        else:
            self._user_removed_augments.discard(aug_id)
            self.owned_augments.append(aug_id)
            if len(self.owned_augments) > 4:
                self.owned_augments = self.owned_augments[-4:]
            msg = f"已记录本局海克斯：{catalog.name(aug_id)}"
            if unlocks_comp_id and find_comp(catalog, unlocks_comp_id):
                comp = find_comp(catalog, unlocks_comp_id)
                msg += f" · 已自动解锁专属路线「{comp['name']}」"
            # Picking an augment completes the augment round: return overlay immediately to comp advice.
            self.last_augment_comparison = None
            self._active_aug_session = None
            self._pending_aug_pick = None
            self._pillar_confirm_votes.clear()
            self._augment_view_exited_stage = None
            if isinstance(self.last_board_scan, dict):
                self.last_board_scan.pop("augment_comparison", None)
                self.last_board_scan.pop("augment_choices", None)
        self.state.augments = list(self.owned_augments)
        self._save_active_match_state()
        self.last_direction_sig = None
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        self.set_status(msg)
        debug.record("augment.owned_updated", owned=list(self.owned_augments), unlocks_comp=unlocks_comp_id)

    def switch_auto_augment(self, old_id, new_id):
        """1-click correction to replace an auto-captured augment with another choice from the same round."""
        catalog = self.ranking_catalog or self.catalog
        if not new_id or not catalog:
            return
        if old_id in self.owned_augments:
            idx = self.owned_augments.index(old_id)
            self.owned_augments[idx] = new_id
        elif new_id not in self.owned_augments:
            self.owned_augments.append(new_id)
        if isinstance(self._last_auto_aug_round, dict):
            self._last_auto_aug_round["picked"] = new_id
        self.state.augments = list(self.owned_augments)
        self._save_active_match_state()
        self.last_direction_sig = None
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        self.set_status(f"已更正本轮海克斯为：{catalog.display_name(new_id)}")
        debug.record("augment.auto_switched", old=old_id, new=new_id)

    def toggle_manual_unit_star(self, unit_id, is_three_star=False):
        """1-click toggle on an overlay roster portrait to mark 2★/3★ (stop shop highlight) or resume highlighting."""
        if not unit_id:
            return
        catalog = self.ranking_catalog or self.catalog
        uname = catalog.name(unit_id) if catalog else str(unit_id)
        target_star = 3 if is_three_star else 2
        eff_stars = 0
        if isinstance(self.last_board_scan, dict):
            m_map = self.last_board_scan.get("manual_unit_stars") or {}
            if unit_id in m_map:
                eff_stars = int(m_map[unit_id] or 0)
            else:
                eff_stars = int((self.last_board_scan.get("unit_stars") or {}).get(unit_id, 0) or 0)
                for u in (self.last_board_scan.get("recap_units") or ()):
                    if isinstance(u, dict) and u.get("id") == unit_id and u.get("stars_known"):
                        eff_stars = max(eff_stars, int(u.get("stars") or 0))
        if eff_stars >= target_star:
            self.manual_unit_stars[unit_id] = 1
            self.set_status(f"已恢复【{uname}】商店高亮。")
        else:
            self.manual_unit_stars[unit_id] = target_star
            star_lbl = "三星" if target_star >= 3 else "二星"
            self.set_status(f"已手动标记【{uname}】已{star_lbl}（立即停止商店高亮）。")
        if isinstance(self.last_board_scan, dict):
            self._inject_unit_star_overrides(self.last_board_scan)
        self.update_overlay()

    def _inject_unit_star_overrides(self, scan_dict):
        """Merge shop-inferred 2★/3★ stars and manual portrait overrides into a scan dict."""
        if not isinstance(scan_dict, dict):
            return
        merged = dict(scan_dict.get("unit_stars") or {})
        inferred = getattr(self, "inferred_unit_stars", None)
        for uid, st in (inferred.items() if isinstance(inferred, dict) else ()):
            if uid and isinstance(st, int) and st >= 2:
                merged[uid] = max(int(merged.get(uid, 0) or 0), st)
        if merged:
            scan_dict["unit_stars"] = merged
        manual_raw = getattr(self, "manual_unit_stars", None)
        manual = dict(manual_raw) if isinstance(manual_raw, dict) else {}
        if manual:
            scan_dict["manual_unit_stars"] = manual
        else:
            scan_dict.pop("manual_unit_stars", None)
        bought_raw = getattr(self, "match_bought_counts", None)
        bought = dict(bought_raw) if isinstance(bought_raw, dict) else {}
        if bought:
            scan_dict["match_bought_counts"] = bought
        else:
            scan_dict.pop("match_bought_counts", None)

    def _record_external_board_copies(self, scan_dict):
        """Credit 1 external copy (orb/carousel/augment) when a unit appears on board with 0 shop purchases."""
        if not isinstance(scan_dict, dict):
            return
        from ..overlay_model import _infer_board_ids
        board_ids = _infer_board_ids(scan_dict)
        if not board_ids:
            return
        ext = getattr(self, "external_unit_copies", None)
        if ext is None:
            ext = {}
            self.external_unit_copies = ext
        bought = getattr(self, "match_bought_counts", None) or {}
        for uid in board_ids:
            if uid and bought.get(uid, 0) == 0 and uid not in ext:
                ext[uid] = 1

    def _track_match_shop_purchases(self, shop_units, shop_upgrade_ready=None):
        """Full-match zero-false-positive 2★/3★ inference via shop purchase counting + external copies."""
        cur = list((shop_units or [])[:5])
        if len(cur) < 5:
            cur.extend([None] * (5 - len(cur)))
        if not any(cur):
            return False

        base = getattr(self, "_prev_match_shop", None)
        if base is None or len(base) != 5:
            self._prev_match_shop = list(cur)
            self._prev_match_upgrade_slots = [False] * 5
            self._match_counted_slots = {}
            return False

        # Brand-new shop roll appeared -> reset baseline
        replaced_new = sum(1 for a, b in zip(base, cur) if b is not None and a is not None and a != b)
        if replaced_new >= 1:
            self._prev_match_shop = list(cur)
            self._prev_match_upgrade_slots = [False] * 5
            self._match_counted_slots = {}
            return False

        # Fill in previously unreadable slots
        for idx, (a, b) in enumerate(zip(base, cur)):
            if a is None and b is not None:
                base[idx] = b

        kept_same = sum(1 for a, b in zip(base, cur) if a and b and a == b)
        if kept_same < 1:
            return False

        changed_stars = False
        # Self-healing rollback if an OCR flicker falsely counted a slot that immediately reappeared
        for idx in list(self._match_counted_slots):
            uid, _, prev_inf = self._match_counted_slots[idx]
            if cur[idx] == uid:
                rem = self.match_bought_counts.get(uid, 0) - 1
                if rem <= 0:
                    self.match_bought_counts.pop(uid, None)
                else:
                    self.match_bought_counts[uid] = rem
                if prev_inf == 0:
                    self.inferred_unit_stars.pop(uid, None)
                else:
                    self.inferred_unit_stars[uid] = prev_inf
                del self._match_counted_slots[idx]
                changed_stars = True

        ext_copies = getattr(self, "external_unit_copies", None) or {}
        # Count newly bought (vanished) shop slots at most once per roll
        for idx, (a, b) in enumerate(zip(base, cur)):
            if a and b is None and idx not in self._match_counted_slots:
                prev_inf = int(self.inferred_unit_stars.get(a, 0) or 0)
                self._match_counted_slots[idx] = (a, False, prev_inf)
                new_cnt = self.match_bought_counts.get(a, 0) + 1
                self.match_bought_counts[a] = new_cnt
                ext_n = int(ext_copies.get(a, 0) or 0)
                total_cnt = new_cnt + ext_n
                new_star = prev_inf
                if total_cnt >= 9:
                    new_star = max(new_star, 3)
                elif total_cnt >= 3:
                    new_star = max(new_star, 2)
                if new_star > prev_inf:
                    self.inferred_unit_stars[a] = new_star
                    changed_stars = True
                    debug.record(
                        "shop.unit_star_inferred",
                        unit=a,
                        stars=new_star,
                        bought=new_cnt,
                        external=ext_n,
                        via="buy_count_plus_ext" if ext_n > 0 else "buy_count",
                    )
        return changed_stars

    def toggle_manual_item(self, item_id):
        """Toggle manual owned/unowned correction for a core completed item."""
        catalog = self.ranking_catalog or self.catalog
        biid = base_item_id(item_id) if item_id else None
        if not biid:
            return
        scan = self.last_board_scan or {}
        scanned = Counter(
            base_item_id(x) for x in (
                list(scan.get("equipped_items") or [])
                + list(scan.get("bench_equipped_items") or [])
                + list(scan.get("inventory_items") or [])
            ) if x and "Component_" not in x
        )
        currently_owned = (
            (biid not in self.manual_ignored_items and scanned.get(biid, 0) > 0)
            or self.manual_owned_items.get(biid, 0) > 0
        )
        nm = catalog.name(biid) if catalog else biid
        if currently_owned:
            if self.manual_owned_items.get(biid, 0) > 0:
                self.manual_owned_items[biid] -= 1
                if self.manual_owned_items[biid] <= 0:
                    del self.manual_owned_items[biid]
            else:
                self.manual_ignored_items.add(biid)
            self.set_status(f"已取消「{nm}」已有标记，恢复计入装备缺口。")
        else:
            self.manual_ignored_items.discard(biid)
            self.manual_owned_items[biid] += 1
            self.set_status(f"已手动标记已有成装「{nm}」，已从缺口与选秀抢件中扣除。")
        self.last_direction_sig = None
        self.update_overlay()
        debug.record("item.manual_toggled", item=biid, manual_owned=dict(self.manual_owned_items),
                     manual_ignored=sorted(self.manual_ignored_items))

    def adjust_stage1_bought(self, uid, delta):
        """Adjust Stage 1 tracked bench purchase count (+1 on left-click, -1 on right-click)."""
        if not uid:
            return
        cur = int(self.stage1_bought_counts.get(uid, 0))
        nxt = max(0, min(9, cur + int(delta)))
        if nxt <= 0:
            self.stage1_bought_counts.pop(uid, None)
        else:
            self.stage1_bought_counts[uid] = nxt
        if isinstance(self.last_board_scan, dict):
            self.last_board_scan["stage1_owned_counts"] = dict(self.stage1_bought_counts)
        self.update_overlay()
        cat = self.ranking_catalog or self.catalog
        nm = cat.name(uid) if cat else uid
        self.set_status(f"已调整 1 阶段备战记录：{nm} ×{nxt}" if nxt > 0 else f"已移除 1 阶段备战记录：{nm}")

    def dismiss_pending_aug_pick(self):
        self._pending_aug_pick = None
        self._pillar_confirm_votes.clear()
        self.update_overlay()

    def _cursor_inside_own_overlay(self, px, py) -> bool:
        """Check whether physical screen point (px, py) falls inside TDE's own overlay or detail popup."""
        if not self.overlay:
            return False
        user = getattr(getattr(ctypes, "windll", None), "user32", None)
        for w in (self.overlay, getattr(self.overlay, "detail_popup", None)):
            if not w or not w.isVisible():
                continue
            try:
                if user is not None:
                    rect = wintypes.RECT()
                    if user.GetWindowRect(wintypes.HWND(int(w.winId())), ctypes.byref(rect)):
                        if rect.left <= px <= rect.right and rect.top <= py <= rect.bottom:
                            return True
                        continue
                dpr = float(w.devicePixelRatioF() or 1.0)
                fg = w.frameGeometry()
                scr = w.screen()
                sg = scr.geometry() if scr else None
                ox, oy = (sg.x(), sg.y()) if sg else (0, 0)
                left = ox + (fg.left() - ox) * dpr
                top = oy + (fg.top() - oy) * dpr
                right = left + fg.width() * dpr
                bottom = top + fg.height() * dpr
                if left <= px <= right and top <= py <= bottom:
                    return True
            except Exception:
                continue
        return False

    def _trigger_post_augment_click_scan(self):
        """Fast follow-up scan right after player clicks an augment card or reroll button."""
        session = self._active_aug_session
        if self.closed or session is None or self.board_scan_busy or _augment_session_frozen(session):
            return
        self.scan_current_board(trigger="auto")

    def _trigger_augment_reroll_fast_scan(self, reroll_ts=None, session_id=None):
        """Ultra-fast augment-only OCR refresh (~80-150ms) right after clicking a reroll button."""
        session = self._active_aug_session
        if self.closed or session is None or self.aug_reroll_busy or _augment_session_frozen(session):
            return
        if session_id is not None and session.get("session_id") != session_id:
            return
        scanner = self.board_scanner
        if scanner is None:
            self._trigger_post_augment_click_scan()
            return
        idx = self.window_picker.currentIndex()
        win_obj = self.windows[idx] if 0 <= idx < len(self.windows) else None
        if not win_obj or not capture.is_foreground(win_obj):
            return
        self.aug_reroll_busy = True
        generation = self.capture_generation
        result_session_id = session.get("session_id")
        cal = dict(self.calibration)
        context = copy_context()

        def run():
            try:
                img = (self.game_frames.foreground_frame(win_obj) if win_obj.standalone
                       else capture.capture(win_obj, foreground_only=True))
                if img is None:
                    self.aug_reroll_results.put((None, generation, reroll_ts, "no_frame", result_session_id))
                    return
                res = scanner.scan_augment_choices_only(img, calibration=cal)
                self.aug_reroll_results.put((res, generation, reroll_ts, None, result_session_id))
            except Exception as err:
                self.aug_reroll_results.put((None, generation, reroll_ts, str(err), result_session_id))

        try:
            threading.Thread(target=lambda: context.run(run), name="augment.reroll_fast_scan", daemon=True).start()
        except Exception as err:
            self.aug_reroll_busy = False
            debug.record("augment.reroll_start_failed", error=type(err).__name__)

    def drain_aug_reroll_scan(self):
        try:
            while True:
                item = self.aug_reroll_results.get_nowait()
                if len(item) == 5:
                    res, generation, reroll_ts, error, result_session_id = item
                else:
                    res, generation, reroll_ts, error = item
                    result_session_id = None
                self.aug_reroll_busy = False
                if generation != self.capture_generation or self.closed or error or not isinstance(res, dict):
                    continue
                session = self._active_aug_session
                if session is None or _augment_session_frozen(session):
                    continue
                current_session_id = session.get("session_id")
                if result_session_id is None:
                    # Legacy 4-tuple test/result without a session token is only accepted by a
                    # session that itself carries no token; new sessions always tag their results.
                    if current_session_id is not None:
                        continue
                elif result_session_id != current_session_id:
                    continue
                new_choices = list(res.get("augment_choices") or [])
                if not new_choices or sum(1 for c in new_choices if c) < 2:
                    continue
                prev_choices = list(session.get("choices") or [])
                if new_choices != prev_choices:
                    session["choices"] = list(new_choices)
                    self._recent_modal_choices.update(c for c in new_choices if c)
                    if isinstance(self.last_board_scan, dict):
                        self.last_board_scan["augment_choices"] = list(new_choices)
                        self.last_board_scan["augment_readings"] = list(res.get("augment_readings") or [])
                        self.last_board_scan["aug_raw"] = dict(res.get("aug_raw") or {})
                    self.last_board_scan_time = time.monotonic()
                    cat = self.ranking_catalog or self.catalog
                    debug.record(
                        "augment.reroll_fast_scan",
                        elapsed_ms=res.get("elapsed_ms", 0.0),
                        choices=[cat.name(c) if (c and cat) else None for c in new_choices],
                    )
                    self.update_overlay()
        except queue.Empty:
            pass

    def _poll_augment_cursor(self):
        if self.closed or self._active_aug_session is None or _augment_session_frozen(self._active_aug_session):
            return
        idx = self.window_picker.currentIndex()
        win_obj = self.windows[idx] if 0 <= idx < len(self.windows) else None
        if win_obj and capture.is_foreground(win_obj):
            self._sample_augment_cursor_slot(win_obj)

    def _sample_augment_cursor_slot(self, win_obj=None):
        """Read-only Win32 physical-pixel click & stable-hover capture while 3-augment modal is open."""
        session = self._active_aug_session
        if not session or session.get("click_locked") or _augment_session_frozen(session):
            return
        if win_obj is None:
            idx = self.window_picker.currentIndex()
            win_obj = self.windows[idx] if 0 <= idx < len(self.windows) else None
        if not win_obj:
            return
        try:
            user = ctypes.windll.user32
            pt = wintypes.POINT()
            if not user.GetCursorPos(ctypes.byref(pt)):
                return
            async_state = int(user.GetAsyncKeyState(0x01))
            # Check ONLY bit 0x8000 (currently pressed down right now); never use bit 0x0001 which latches
            # earlier clicks (e.g. reroll button clicks) and falsely locks onto a hovered card!
            lbtn_pressed = bool(async_state & 0x8000)
            if self._cursor_inside_own_overlay(pt.x, pt.y):
                return
            rect = wintypes.RECT()
            origin = wintypes.POINT(0, 0)
            hwnd = getattr(win_obj, "handle", None)
            if (
                hwnd
                and user.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect))
                and user.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(origin))
                and rect.right > 0
                and rect.bottom > 0
            ):
                cx, cy, cw, ch = origin.x, origin.y, rect.right, rect.bottom
            elif hwnd and user.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)) and rect.right > rect.left and rect.bottom > rect.top:
                cx, cy, cw, ch = rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
            else:
                return
            rx = (pt.x - cx) / float(cw)
            ry = (pt.y - cy) / float(ch)
        except Exception:
            return
        now = time.monotonic()
        # Reroll button row below the 3 cards (ry ~ 0.70..0.87): clicking here triggers instant augment-only fast re-scan, never a pick.
        if 0.70 < ry <= 0.87 and 0.13 <= rx <= 0.87:
            if lbtn_pressed and (now - float(session.get("last_reroll_click_ts") or 0.0)) > 0.55:
                session["last_reroll_click_ts"] = now
                session_id = session.get("session_id")
                QTimer.singleShot(360, lambda ts=now, sid=session_id: self._trigger_augment_reroll_fast_scan(ts, sid))
                QTimer.singleShot(780, lambda ts=now, sid=session_id: self._trigger_augment_reroll_fast_scan(ts, sid))
            return
        # Exclude top/bottom HUD chrome outside the 3 augment card bodies.
        if not (0.18 <= ry <= 0.72):
            session["hover_slot"] = None
            session["hover_started_ts"] = 0.0
            return
        slot = None
        if 0.13 <= rx < 0.38:
            slot = 0
        elif 0.38 <= rx < 0.62:
            slot = 1
        elif 0.62 <= rx <= 0.87:
            slot = 2
        if slot is None:
            session["hover_slot"] = None
            session["hover_started_ts"] = 0.0
            return
        choices = session.get("choices") or []
        has_choice = (slot < len(choices) and bool(choices[slot]))
        if has_choice:
            session["last_hover_slot"] = slot
            session["last_hover_ts"] = now
            # Track stable dwell on a card (>= 0.16s) as an anti-cheat-resilient fallback when GetAsyncKeyState is blocked.
            if session.get("hover_slot") != slot:
                session["hover_slot"] = slot
                session["hover_started_ts"] = now
            elif (now - float(session.get("hover_started_ts") or now)) >= 0.16:
                session["last_stable_slot"] = slot
                session["last_stable_ts"] = now
        if lbtn_pressed:
            # Lock on the first real card-body click (even if OCR missed that slot's text)
            # so post-close chessboard clicks/hovers can NEVER overwrite the picked slot.
            session["clicked_slot"] = slot
            session["clicked_ts"] = now
            session["click_locked"] = True
            QTimer.singleShot(650, self._trigger_post_augment_click_scan)

    def exit_augment_view(self):
        """Exit the augment 3-choice or artifact 4-choice view on the overlay and return to comp recommendations."""
        self.last_augment_comparison = None
        # Keep pre-exit evidence (choices/hover/click) but freeze the session: no new cursor
        # clicks, no late reroll results, and auto scans in this round must not re-open the view.
        session = self._active_aug_session
        kept_active = session is not None
        frozen = False
        if isinstance(session, dict):
            session["exited"] = True
            session["frozen"] = True
            frozen = True
        pending = self._pending_aug_pick if isinstance(self._pending_aug_pick, dict) else {}
        stage = None
        if isinstance(session, dict):
            stage = session.get("stage")
        if not stage and isinstance(pending, dict):
            stage = pending.get("stage")
        if not stage and isinstance(self.last_board_scan, dict):
            stage = self.last_board_scan.get("stage")
        if stage:
            self._augment_view_exited_stage = stage
        self._augment_view_exit_version = int(getattr(self, "_augment_view_exit_version", 0)) + 1
        if isinstance(self.last_board_scan, dict):
            self.last_board_scan.pop("augment_comparison", None)
            self.last_board_scan.pop("augment_choices", None)
            self.last_board_scan.pop("artifact_choices", None)
            self.last_board_scan.pop("armory_choices", None)
            self.last_board_scan.pop("armory_kind", None)
        debug.record("augment.view_exited", kept_active=kept_active, frozen=frozen, stage=stage)
        self.update_overlay()
        self.set_status("已退出选项界面，回到当前盘面阵容推荐。")

    def reset_overlay_to_initial(self):
        """Reset match progress and return the overlay cleanly to its initial ready state."""
        was_visible = bool(self.overlay and self.overlay.visible)
        self.new_state()
        if was_visible and self.overlay_enabled:
            self.overlay_manual_show = True
            self.update_overlay()
        warning = getattr(self, "_capture_protection_warning", "")
        self.set_status(warning or "悬浮窗已恢复初始状态（已清空上一局盘面、海克斯与锁阵目标）。")

    def clear_owned_augments(self):
        self.owned_augments.clear()
        self._last_auto_aug_round = None
        self._active_aug_session = None
        self._pending_aug_pick = None
        self._pillar_confirm_votes.clear()
        self._augment_view_exited_stage = None
        self._augment_session_generation = int(getattr(self, "_augment_session_generation", 0)) + 1
        self.state.augments = []
        self._save_active_match_state()
        self.quick_lookup.render_list(keep_selection=True)
        self.quick_lookup_overlay.panel.render_list(keep_selection=True)
        self.update_overlay()
        self.set_status("已清空本局已选海克斯记录。")

    def refresh_windows(self):
        self.windows = [w for w in capture.windows() if not w.title.startswith(ASSISTANT_TITLES)]
        self.window_picker.clear()
        for w in self.windows:
            self.window_picker.addItem(f"{w.title.strip()} · {w.width}×{w.height}")
        fg = capture.foreground_handle()
        candidates = [
            i for i, w in enumerate(self.windows)
            if w.standalone or capture.is_likely_game_window(w)
        ]
        if candidates:
            fg_hit = next((i for i in candidates if self.windows[i].handle == fg), None)
            self.window_picker.setCurrentIndex(fg_hit if fg_hit is not None else candidates[0])
        else:
            self.window_picker.setCurrentIndex(-1)

    def resolve_capture_target(self, selected):
        available = [w for w in capture.windows() if not w.title.startswith(ASSISTANT_TITLES)]
        target = capture.resolve_target(selected, available, capture.foreground_handle())
        if target:
            self.windows = available
            self.window_picker.clear()
            for w in available:
                self.window_picker.addItem(f"{w.title.strip()} · {w.width}×{w.height}")
            self.window_picker.setCurrentIndex(next(i for i, w in enumerate(available) if w.handle == target.handle))
        return target

    def _get_board_scanner(self, catalog):
        if self.board_scanner is None or self.board_scanner.catalog is not catalog:
            if self.recap_recognizer is None:
                self.recap_recognizer = RecapRecognizer(catalog)
            if self.item_icons is None:
                self.item_icons = ItemIcons(catalog)
            existing_ocr = getattr(self.board_scanner, "ocr", None)
            self.board_scanner = FastBoardScanner(catalog, ocr=existing_ocr, icons=self.item_icons, recap=self.recap_recognizer)
        return self.board_scanner

    def prepare_board_scanner(self):
        if self.closed or self.board_scanner_warming or not (self.ranking_catalog or self.catalog):
            return
        self.board_scanner_warming = True
        catalog = self.ranking_catalog or self.catalog
        context = copy_context()

        def warm():
            try:
                elapsed = self._get_board_scanner(catalog).warmup()
                debug.record("board.scanner_ready", elapsed_ms=elapsed)
            except Exception as err:
                debug.record("board.scanner_warmup_failed", error=str(err))

        threading.Thread(target=lambda: context.run(warm), name="board.warmup", daemon=True).start()

    def auto_board_scan_changed(self, checked):
        self.auto_board_scan = bool(checked)
        self.overlay_prefs["auto_board_scan"] = self.auto_board_scan
        self._persist_overlay_flags()
        self.quick_lookup.set_auto_scan_checked(self.auto_board_scan)
        self.quick_lookup_overlay.panel.set_auto_scan_checked(self.auto_board_scan)
        cap = self.hotkey_config.get("capture", "F8")
        if self.auto_board_scan:
            self.prepare_board_scanner()
            self.set_status("已开启盘面自动巡检（1 阶段每 3 秒 / 2 阶段起每 5 秒游戏前台静默扫描）。")
        else:
            self.set_status(f"已关闭自动巡检，可随时按 {cap} 或点击「扫描盘面」。")
        debug.record("board.auto_scan_changed", enabled=self.auto_board_scan)

    def clear_board_scan(self):
        self.last_board_scan = None
        self.last_board_scan_time = 0.0
        self.last_board_direction_top = None
        self.last_direction_result = None
        self.last_direction_sig = None
        self.scan_stabilizer.reset()
        self.direction_stabilizer.reset()
        self._match_peak_stage = None
        self._match_peak_level = None
        self.stage1_bought_counts.clear()
        self._prev_stage1_shop = None
        self._stage1_counted_slots.clear()
        self.match_bought_counts.clear()
        self.external_unit_copies.clear()
        self.inferred_unit_stars.clear()
        self.manual_unit_stars.clear()
        self._prev_match_shop = None
        self._prev_match_upgrade_slots = [False] * 5
        self._match_counted_slots.clear()
        self.manual_owned_items.clear()
        self.manual_ignored_items.clear()
        self._active_aug_session = None
        self._last_auto_aug_round = None
        self._pending_aug_pick = None
        self._pillar_confirm_votes.clear()
        self._augment_view_exited_stage = None
        self._augment_view_exit_version = int(getattr(self, "_augment_view_exit_version", 0)) + 1
        self._augment_session_generation = int(getattr(self, "_augment_session_generation", 0)) + 1
        self._user_removed_augments.clear()
        self._recent_modal_choices.clear()
        self._pvp_confirmed_count = 0
        self._last_shop_activity_ts = 0.0
        self._last_armory_trigger_ts = 0.0
        self._empty_scan_streak = 0
        self._pending_scout_ts = 0.0
        self.last_augment_comparison = None
        self._last_shop_fingerprint = None
        self._shop_retry = False
        _pipeline_for(self).reset_shop_retry()
        self.quick_lookup.clear_board_scan()
        self.quick_lookup_overlay.clear_board_scan()
        self.update_overlay()
        self.set_status("已清除当前盘面，恢复纯胜率榜排序。")

    def scan_board_image(self):
        catalog = self.ranking_catalog or self.catalog
        if not catalog or self.board_scan_busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择游戏截图", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if not path:
            return
        try:
            with Image.open(path) as img:
                frame = img.convert("RGB")
        except (OSError, ValueError) as err:
            self.set_status("截图无法读取：" + str(err))
            return
        self._start_board_scan(frame, catalog, restore=False, trigger="import")

    def scan_current_board(self, trigger="button"):
        session = getattr(self, "session", None)
        paused = bool(session and getattr(session, "paused", False))
        uncertain = bool(session and getattr(session, "uncertain", False))
        pipeline = _pipeline_for(self)
        if not pipeline.capture_allowed(paused=paused, uncertain=uncertain):
            if trigger != 'auto':
                self.set_status('当前在大厅或结算页面，进入对局后自动恢复扫描。')
            return
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            self.set_status("请先加载当前赛季资料。")
            return
        if self.board_scan_busy:
            if trigger != "auto":
                self.set_status("正在扫描当前盘面，请稍候。")
            return
        selected = self.window_picker.currentIndex()
        if selected < 0:
            self.refresh_windows()
            selected = self.window_picker.currentIndex()
        if selected < 0:
            if trigger != "auto":
                self.set_status("未找到《云顶之弈》游戏窗口；可先点「导入图定阵」测试。")
            return
        target = self.resolve_capture_target(self.windows[selected])
        if target is None:
            self.refresh_windows()
            selected = self.window_picker.currentIndex()
            target = self.resolve_capture_target(self.windows[selected]) if 0 <= selected < len(self.windows) else None
        if target is None:
            if trigger != "auto":
                self.set_status("游戏窗口暂不可用，等待窗口恢复。")
            return
        if target.standalone and trigger == 'button':
            self._handle_game_window_change(target.handle)
            self._start_board_scan(None, catalog, trigger=trigger, target=target)
            return
        if trigger == "button":
            self.quick_lookup_overlay.hide()
            self.showMinimized()
            try:
                capture.activate(target)
            except ValueError as err:
                self.set_status(str(err))
                self.showNormal()
                return
            QTimer.singleShot(350, lambda: self._capture_board_visible(target, catalog, trigger, restore=True))
        else:
            self._capture_board_visible(target, catalog, trigger, restore=False)

    def _handle_game_window_change(self, hwnd):
        """Mark HWND change for deferred verification so mid-match fullscreen/alt-tab reconnects never wipe state."""
        if not hwnd:
            return
        if self._last_game_hwnd is not None and hwnd != self._last_game_hwnd:
            if self.overlay_prefs.get("auto_new_match", True):
                had_state = bool(
                    self.state.target_comp or self.owned_augments or self.last_board_scan
                    or self._match_peak_stage is not None
                )
                if had_state:
                    self._pending_new_hwnd = True
                    debug.record("match.window_hwnd_changed", old_hwnd=self._last_game_hwnd, new_hwnd=hwnd)
        self._last_game_hwnd = hwnd

    def _capture_board_visible(self, target, catalog, trigger, restore=False):
        session = getattr(self, "session", None)
        paused = bool(session and getattr(session, "paused", False))
        uncertain = bool(session and getattr(session, "uncertain", False))
        if self.closed or self.board_scan_busy or not _pipeline_for(self).capture_allowed(
                paused=paused, uncertain=uncertain):
            return
        self._handle_game_window_change(getattr(target, "handle", None))
        if trigger in ("hotkey", "overlay"):
            self.quick_lookup_overlay.hide()
            self.last_auto_board_attempt = time.monotonic()
        if not capture.is_foreground(target):
            if restore:
                self.showNormal()
            if trigger != "auto":
                self.set_status("请先切到《云顶之弈》游戏窗口再点击刷新或按快捷键扫描。")
            return
        if target.standalone:
            self._start_board_scan(None, catalog, restore=restore, trigger=trigger, target=target)
            return
        if (not self.recording_mode
                and self.overlay and getattr(self.overlay, "excluded_from_capture", False) is not True):
            self.overlay.hide_overlay()
        if trigger not in ("hotkey", "overlay"):
            self.quick_lookup_overlay.hide()
        self.capture_inflight = True
        try:
            image = capture.capture(target, foreground_only=True)
        except Exception as err:
            self.capture_inflight = False
            self._pillar_confirm_votes.clear()
            if restore:
                self.showNormal()
            if trigger != "auto":
                self.set_status("采集失败：" + str(err))
            return
        self.capture_inflight = False
        self._start_board_scan(image, catalog, restore=restore, trigger=trigger)

    def _should_scan_augments(self, trigger):
        """Skip expensive 9-crop augment OCR during non-augment rounds on automatic scans."""
        if trigger != "auto":
            return True
        if self._active_aug_session is not None or self.last_augment_comparison is not None:
            return True
        cur_stage = str((self.last_board_scan or {}).get("stage") or "").strip()
        if not cur_stage:
            return True
        return cur_stage in _AUGMENT_SCAN_STAGES

    def _start_board_scan(self, image, catalog, restore=False, trigger="button", target=None):
        self.board_scan_busy = True
        _pipeline_for(self).begin_ocr()
        self._set_busy_bar(True)
        generation = self.capture_generation
        want_augs = self._should_scan_augments(trigger)
        # Snapshot the visible offers before the worker runs. The modal can close
        # while OCR is running, so the first board frame also needs these hints.
        pending = self._active_aug_session or self._pending_aug_pick or {}
        pillar_choices = ()
        if self.session and pending:
            pillar_choices = _pending_confirmation_choices(
                pending, active_session=pending is self._active_aug_session)
        if trigger != "auto":
            self.set_status("正在扫描当前盘面…")
        exit_version = int(getattr(self, "_augment_view_exit_version", 0))
        session_generation = int(getattr(self, "_augment_session_generation", 0))
        context = copy_context()

        def run():
            try:
                frame = image
                if target is not None:
                    if trigger == 'button' and not capture.is_foreground(target):
                        frame = capture.capture(target)
                    else:
                        frame = self.game_frames.foreground_frame(target)
                hints = {'pillar_choices': pillar_choices} if pillar_choices else {}
                scan = self._get_board_scanner(catalog).scan(frame, scan_augments=want_augs, **hints)
                advisor = self.jev
                if advisor and not advisor.blocked and target is not None and target.standalone and trigger == 'auto':
                    scan['_jev_live'] = True
                    if advisor.vision and frame.info.get('tde_window_capture'):
                        try:
                            scan['_jev_crop'] = shop_crop(frame, scan)
                        except Exception:
                            debug.record('jev.crop_skipped')
                if isinstance(scan, dict):
                    scan["_augment_view_exit_version"] = exit_version
                    scan["_augment_session_generation"] = session_generation
                self.board_scan_results.put((scan, catalog, generation, restore, trigger, None))
            except Exception as err:
                tb = traceback.format_exc()[-600:]
                self.board_scan_results.put((None, catalog, generation, restore, trigger, f"{err} || {tb}"))

        try:
            threading.Thread(target=lambda: context.run(run), name="board.scan", daemon=True).start()
        except Exception as err:
            self.board_scan_busy = False
            self._pillar_confirm_votes.clear()
            self._set_busy_bar(False)
            debug.record("board.scan_start_failed", error=type(err).__name__)

    def _active_augment_target(self, catalog, scan=None):
        """Only adapt augments to a comp when the player has explicitly locked target_comp."""
        if self.state.target_comp and find_comp(catalog, self.state.target_comp):
            return self.state.target_comp
        return None

    def _effective_calibration(self):
        return load_calibration()

    def _track_stage1_shop_purchases(self, stage, shop_units):
        """Infer bought 1-2 cost bench/board units in Stage 1 via flicker-proof shop-slot diffs.

        Each slot within a given shop roll can be counted as purchased at most ONCE.
        If a slot flickers None on a single bad OCR frame and reappears as the same card on the
        next frame of the same shop roll, the transient increment is rolled back automatically.
        """
        st_tuple = _parse_stage_tuple(stage)
        if st_tuple is not None and st_tuple >= (2, 2):
            if self.stage1_bought_counts or self._prev_stage1_shop is not None or self._stage1_counted_slots:
                self.stage1_bought_counts.clear()
                self._prev_stage1_shop = None
                self._stage1_counted_slots.clear()
            return
        if st_tuple is None or st_tuple[0] != 1:
            return
        cur = list((shop_units or [])[:5])
        if len(cur) < 5:
            cur.extend([None] * (5 - len(cur)))
        if not any(cur):
            return
        base = self._prev_stage1_shop
        if base is None or len(base) != 5:
            self._prev_stage1_shop = list(cur)
            self._stage1_counted_slots.clear()
            return

        # Detect whether a brand-new shop roll appeared (any slot shows a different champion than baseline).
        replaced_new = sum(1 for a, b in zip(base, cur) if b is not None and a is not None and a != b)
        if replaced_new >= 1:
            self._prev_stage1_shop = list(cur)
            self._stage1_counted_slots.clear()
            return

        # Fill in any previously unseen (None) baseline slot that just became readable.
        for idx, (a, b) in enumerate(zip(base, cur)):
            if a is None and b is not None:
                base[idx] = b

        kept_same = sum(1 for a, b in zip(base, cur) if a and b and a == b)
        if kept_same < 1:
            return

        # Self-healing rollback: if a slot counted as bought reappears with the exact same card, undo flicker.
        for idx in list(self._stage1_counted_slots):
            uid = self._stage1_counted_slots[idx]
            if cur[idx] == uid:
                rem = self.stage1_bought_counts.get(uid, 0) - 1
                if rem <= 0:
                    self.stage1_bought_counts.pop(uid, None)
                else:
                    self.stage1_bought_counts[uid] = rem
                del self._stage1_counted_slots[idx]

        # Count newly vanished slots at most ONCE per shop roll.
        newly_bought = []
        for idx, (a, b) in enumerate(zip(base, cur)):
            if a and b is None and idx not in self._stage1_counted_slots:
                self._stage1_counted_slots[idx] = a
                self.stage1_bought_counts[a] = self.stage1_bought_counts.get(a, 0) + 1
                newly_bought.append(a)
        if newly_bought:
            debug.record("stage1.bench_purchase_inferred", bought=newly_bought, totals=dict(self.stage1_bought_counts))

    def _record_unlocked_champions(self, scan_dict):
        """Remember S19 unlockable champions once seen on board/recap or in the shop during this match."""
        if not isinstance(scan_dict, dict):
            return
        from ..s19_mechanics import load_s19_mechanics
        cmech = (load_s19_mechanics() or {}).get("champions") or {}
        seen_now = set()
        for row in (scan_dict.get("recap_units") or ()):
            if isinstance(row, dict) and row.get("id"):
                seen_now.add(str(row["id"]))
        for uid, st in (scan_dict.get("unit_stars") or {}).items():
            if uid and isinstance(st, int) and st >= 1:
                seen_now.add(str(uid))
        for uid in (scan_dict.get("shop_units") or ()):
            if uid:
                seen_now.add(str(uid))
        newly = [uid for uid in seen_now if uid not in self.unlocked_champions and isinstance((cmech.get(uid) or {}).get("unlock"), dict)]
        if newly:
            self.unlocked_champions.update(newly)
            self._save_active_match_state()
            debug.record("match.champions_unlocked", unlocked=newly)

    def _with_manual_overrides(self, scan_dict):
        out = dict(scan_dict or {})
        if self.manual_owned_items:
            out["manual_owned_items"] = list(self.manual_owned_items.elements())
        if self.manual_ignored_items:
            out["manual_ignored_items"] = sorted(self.manual_ignored_items)
        if self.unlocked_champions:
            merged = set(out.get("unlocked_units") or ()) | self.unlocked_champions
            out["unlocked_units"] = sorted(merged)
        if getattr(self, "gwen_salvage_encounter", False):
            out["gwen_salvage_encounter"] = True
        return out

    def _apply_board_scan(self, scan, catalog, restore, trigger):
        exit_version = scan.pop("_augment_view_exit_version", None) if isinstance(scan, dict) else None
        session_generation = scan.pop("_augment_session_generation", None) if isinstance(scan, dict) else None
        current_exit_version = int(getattr(self, "_augment_view_exit_version", 0))
        current_generation = int(getattr(self, "_augment_session_generation", 0))
        stale_exit_scan = exit_version is not None and exit_version != current_exit_version
        stale_session_generation = (
            session_generation is not None and session_generation != current_generation
        )
        if stale_exit_scan or stale_session_generation:
            # Discard a frame dispatched before an exit or session-generation invalidation
            # before skip checks, Stage 1 cleanup, pending conversion or board progression.
            debug.record("augment.stale_scan_ignored",
                         stage=scan.get("stage") if isinstance(scan, dict) else None,
                         trigger=trigger, source="frame",
                         exit_version=exit_version, current_version=current_exit_version,
                         session_generation=session_generation, current_generation=current_generation,
                         stale_exit=stale_exit_scan, stale_generation=stale_session_generation)
            return
        if self._should_skip_board_scan_frame(scan, trigger):
            self._pillar_confirm_votes.clear()
            return
        _pipeline_for(self).begin_rule_decide()
        self._update_match_progress_from_scan(scan)
        stabilized, elapsed = self._stabilize_board_scan(scan, trigger)
        if stabilized.get("augment_choices"):
            self._apply_augment_scan(
                stabilized, catalog, restore, trigger, elapsed,
                exit_version=exit_version, session_generation=session_generation,
            )
            return
        self._resolve_pending_augment_choice(stabilized)
        self._finalize_board_scan(stabilized, catalog, restore, elapsed, trigger)

    def _should_skip_board_scan_frame(self, scan, trigger):
        # Self-verify guard (empty lobby backoff + scout 2-frame anti-pollution) delegated to pipeline.
        decision = _pipeline_for(self).verify_frame(
            scan, trigger, self.last_board_scan,
            now_ts=time.monotonic(),
            empty_streak=getattr(self, "_empty_scan_streak", 0),
            pending_scout_ts=getattr(self, "_pending_scout_ts", 0.0),
        )
        self._empty_scan_streak = decision.empty_streak
        self._pending_scout_ts = decision.pending_scout_ts
        if decision.saw_lobby_gap:
            self._saw_lobby_gap = True
        if decision.record_empty:
            elapsed = scan.get("elapsed_ms", 0) if isinstance(scan, dict) else 0
            debug.record("board.idle_frame_skipped", streak=self._empty_scan_streak, elapsed_ms=elapsed)
        elif decision.record_scout:
            debug.record(
                "board.scout_frame_ignored",
                stage=scan.get("stage") if isinstance(scan, dict) else None,
                traits=[t.get("name") for t in ((scan.get("traits") or ()) if isinstance(scan, dict) else ())
                        if isinstance(t, dict) and t.get("active")],
            )
        if decision.skip:
            self._pillar_confirm_votes.clear()
        return decision.skip

    def _update_match_progress_from_scan(self, scan):
        prev_ref = dict(self.last_board_scan or {})
        if self._match_peak_stage is not None:
            cur_prev = _parse_stage_tuple(prev_ref.get("stage"))
            if cur_prev is None or self._match_peak_stage > cur_prev:
                prev_ref["stage"] = f"{self._match_peak_stage[0]}-{self._match_peak_stage[1]}"
        if isinstance(self._match_peak_level, int):
            prev_lv = prev_ref.get("level")
            if not isinstance(prev_lv, int) or self._match_peak_level > prev_lv:
                prev_ref["level"] = self._match_peak_level
        new_st_now = _parse_stage_tuple(scan.get("stage"))
        new_lv_now = scan.get("level")
        pending_new_hwnd = bool(getattr(self, "_pending_new_hwnd", False))
        lobby_returned_early = bool(
            (self._saw_lobby_gap or pending_new_hwnd)
            and not (getattr(self, "session", None) and self.session.match)
            and (
                (new_st_now is not None and new_st_now[0] == 1)
                or (isinstance(new_lv_now, int) and 1 <= new_lv_now <= 3)
                or (new_st_now == (2, 1) and isinstance(new_lv_now, int) and new_lv_now <= 4)
            )
            and (self.state.target_comp or self.owned_augments or self._match_peak_stage is not None)
        )
        raw_new_match = bool(
            self.overlay_prefs.get("auto_new_match", True)
            and (is_new_match_transition(prev_ref, scan) or lobby_returned_early)
        )
        if raw_new_match:
            reset_reason = "new_game_window" if pending_new_hwnd else "auto_new_match"
            # When stage OCR missed (None), require 2 consecutive confirming scans before wiping a live match.
            if new_st_now is None and not lobby_returned_early:
                self._pending_new_match_streak += 1
                if self._pending_new_match_streak >= 2:
                    self._pending_new_match_streak = 0
                    self._pending_new_hwnd = False
                    self._reset_match_progress(reason=reset_reason)
            else:
                self._pending_new_match_streak = 0
                self._pending_new_hwnd = False
                self._reset_match_progress(reason=reset_reason)
        else:
            self._pending_new_match_streak = 0
            if pending_new_hwnd and (new_st_now is not None or isinstance(new_lv_now, int)):
                self._pending_new_hwnd = False
                debug.record(
                    "match.window_hwnd_reattached_same_match",
                    stage=scan.get("stage"),
                    level=scan.get("level"),
                )
        # Hard invariant: Stage 1 (1-1..1-4) can never legitimately carry owned augments or
        # unresolved pending augment evidence from a prior match.
        if new_st_now is not None and new_st_now[0] == 1 and (
                self.owned_augments or self.unlocked_champions or self._pending_aug_pick or self._active_aug_session):
            stale_augs = list(self.owned_augments)
            self.owned_augments = []
            self._aug_round_burst_until = 0.0
            self._aug_burst_stage = None
            self.state.augments = []
            self.unlocked_champions.clear()
            self._last_auto_aug_round = None
            self._pending_aug_pick = None
            self._active_aug_session = None
            self._pillar_confirm_votes.clear()
            self._augment_view_exited_stage = None
            self._save_active_match_state()
            debug.record("augment.stage1_stale_cleared", cleared=stale_augs, stage=scan.get("stage"))
        if new_st_now is not None or isinstance(new_lv_now, int):
            self._saw_lobby_gap = False
        st_tuple = _parse_stage_tuple(scan.get("stage"))
        if st_tuple is not None and (self._match_peak_stage is None or st_tuple > self._match_peak_stage):
            self._match_peak_stage = st_tuple
        lv_val = scan.get("level")
        if isinstance(lv_val, int) and (self._match_peak_level is None or lv_val > self._match_peak_level):
            self._match_peak_level = lv_val
        self.detected_layout = "pvp"

    def _stabilize_board_scan(self, scan, trigger):
        # Stabilize combat-VFX occlusions on live/auto scans while keeping augment & shop fresh
        crop = scan.pop('_jev_crop', None)
        live = scan.pop('_jev_live', False)
        stabilized = self.scan_stabilizer.stabilize(scan) if trigger in ("auto", "hotkey", "button", "overlay") else dict(scan)
        if stabilized.get("gwen_salvage_encounter") and not self.gwen_salvage_encounter:
            self.gwen_salvage_encounter = True
            self._save_active_match_state()
            debug.record("encounter.detected", encounter="gwen_salvage", stage=stabilized.get("stage"))
        if self.gwen_salvage_encounter:
            stabilized["gwen_salvage_encounter"] = True
        self._record_unlocked_champions(stabilized)
        if self.unlocked_champions:
            stabilized["unlocked_units"] = sorted(self.unlocked_champions)
        self._track_stage1_shop_purchases(stabilized.get("stage"), stabilized.get("shop_units"))
        self._track_match_shop_purchases(stabilized.get("shop_units"), stabilized.get("shop_upgrade_ready"))
        self._record_external_board_copies(stabilized)
        self._inject_unit_star_overrides(stabilized)
        st_s = str(stabilized.get("stage") or "")
        if self.stage1_bought_counts and (st_s.startswith("1-") or st_s == "2-1"):
            stabilized["stage1_owned_counts"] = dict(self.stage1_bought_counts)
        if self.jev:
            self.jev.observe(stabilized if live else None, crop)
        self.last_board_scan = stabilized
        self.last_board_scan_time = time.monotonic()
        elapsed = stabilized.get("elapsed_ms", 0)
        return stabilized, elapsed

    def _apply_augment_scan(self, stabilized, catalog, restore, trigger, elapsed,
                            exit_version=None, session_generation=None):
        stage = stabilized.get("stage")
        choices = list(stabilized["augment_choices"])
        current_exit_version = int(getattr(self, "_augment_view_exit_version", 0))
        current_generation = int(getattr(self, "_augment_session_generation", 0))
        stale_exit_scan = exit_version is not None and exit_version != current_exit_version
        stale_session_generation = (
            session_generation is not None and session_generation != current_generation
        )
        if stale_exit_scan or stale_session_generation:
            # A full/non-auto scan dispatched before an exit or before a session-generation
            # invalidation returned late: discard the augment part BEFORE touching any augment
            # state (never clear exit marker, rebuild active/pending, or pop the view back).
            stabilized.pop("augment_choices", None)
            if isinstance(self.last_board_scan, dict):
                self.last_board_scan.pop("augment_choices", None)
            debug.record("augment.stale_scan_ignored", stage=stage, trigger=trigger,
                         exit_version=exit_version, current_version=current_exit_version,
                         session_generation=session_generation, current_generation=current_generation,
                         stale_exit=stale_exit_scan, stale_generation=stale_session_generation)
            self.update_overlay()
            return
        self._recent_modal_choices.update(c for c in choices if c)
        self._pillar_confirm_votes.clear()
        exited_stage = getattr(self, "_augment_view_exited_stage", None)
        if exited_stage is not None and exited_stage != stage:
            self._augment_view_exited_stage = None
            exited_stage = None
        is_new_sess = (self._active_aug_session is None or self._active_aug_session.get("stage") != stage)
        # Preserve a previously confirmed slot when hovering a card enlarges/occludes its title
        # into a transient blank reading (never blocks real rerolls where a new ID or reroll click occurs).
        if not is_new_sess:
            prev_choices = list(self._active_aug_session.get("choices") or [])
            last_rr = float(self._active_aug_session.get("last_reroll_click_ts") or 0.0)
            if len(prev_choices) == len(choices) and (time.monotonic() - last_rr) > 3.0:
                merged_choices = []
                for prev_c, cur_c in zip(prev_choices, choices):
                    merged_choices.append(cur_c or prev_c)
                if merged_choices != choices:
                    choices = merged_choices
                    stabilized["augment_choices"] = list(choices)
        # If the augment modal re-opens on the SAME stage shortly after an auto-capture, the player had
        # merely clicked "Hide Augments" to inspect the board — roll back that premature capture!
        if is_new_sess and isinstance(self._last_auto_aug_round, dict):
            prev_round = self._last_auto_aug_round
            if (
                prev_round.get("stage") == stage
                and (time.monotonic() - float(prev_round.get("ts") or 0.0)) <= 35.0
            ):
                premature_id = prev_round.get("picked")
                if premature_id and premature_id in self.owned_augments:
                    self.owned_augments.remove(premature_id)
                    self.state.augments = list(self.owned_augments)
                    self._save_active_match_state()
                    debug.record("augment.hide_modal_rollback", rolled_back=premature_id, stage=stage)
                self._last_auto_aug_round = None
        suppress_view = bool(exited_stage == stage and trigger == "auto")
        explicit_reenter = bool(exited_stage == stage and trigger != "auto")
        if suppress_view:
            session = self._active_aug_session
            if isinstance(session, dict) and not _augment_session_frozen(session):
                session["exited"] = True
                session["frozen"] = True
            normalized_choices = [c for c in choices if c]
            if _augment_session_frozen(session) and session.get("stage") == stage:
                if list(session.get("choices") or []) != choices:
                    # OCR saw a new roll after exit: invalidate click/hover evidence tied to old cards
                    # but keep the session frozen and do not re-open the view.
                    session["choices"] = list(choices)
                    session["clicked_slot"] = None
                    session["clicked_ts"] = 0.0
                    session["last_stable_slot"] = None
                    session["last_stable_ts"] = 0.0
                    session["hover_slot"] = None
                    session["hover_started_ts"] = 0.0
                    session["last_hover_slot"] = None
                    session["last_hover_ts"] = 0.0
                    session["click_locked"] = False
            pending = self._pending_aug_pick
            if isinstance(pending, dict) and pending.get("stage") == stage:
                pending_choices = [c for c in (pending.get("choices") or ()) if c]
                if pending_choices != normalized_choices:
                    age = _pending_age(pending)
                    if age is not None and age <= _PENDING_AUG_CONFIRM_WINDOW_S:
                        # Replace the pending object (old in-flight probes fail identity) while
                        # preserving the original deadline; candidate change never renews 120s.
                        replacement = {"choices": normalized_choices, "stage": stage,
                                       "closed_at": pending.get("closed_at")}
                        if "generation" in pending:
                            replacement["generation"] = pending["generation"]
                        self._pending_aug_pick = replacement
                    else:
                        # Expired or invalid original timestamp must never be revived.
                        self._pending_aug_pick = None
                    self._pillar_confirm_votes.clear()
            self._pillar_confirm_votes.clear()
            stabilized.pop("augment_choices", None)
            if isinstance(self.last_board_scan, dict):
                self.last_board_scan.pop("augment_choices", None)
                self.last_board_scan.pop("augment_comparison", None)
            self.last_augment_comparison = None
            debug.record("augment.view_suppressed", stage=stage, trigger=trigger, choices=choices)
            self.update_overlay()
            return
        if explicit_reenter:
            self._augment_view_exited_stage = None
            session = self._active_aug_session
            if _augment_session_frozen(session) and session.get("stage") == stage:
                session["exited"] = False
                session["frozen"] = False
                # Rotate the session token so stale reroll results from before re-entry are dropped,
                # and clear pre-exit click/hover evidence so old clicks cannot bypass two-vote confirmation.
                session["session_id"] = time.monotonic_ns()
                session["clicked_slot"] = None
                session["clicked_ts"] = 0.0
                session["click_locked"] = False
                session["last_hover_slot"] = None
                session["last_hover_ts"] = 0.0
                session["hover_slot"] = None
                session["hover_started_ts"] = 0.0
                session["last_stable_slot"] = None
                session["last_stable_ts"] = 0.0
            self._pillar_confirm_votes.clear()
        rerolled = (not is_new_sess and list(self._active_aug_session.get("choices") or []) != choices)
        if is_new_sess or rerolled:
            self._pending_aug_pick = None
            self._pillar_confirm_votes.clear()
            self._augment_view_exited_stage = None
            try:
                # Flush stale Win32 GetAsyncKeyState bit-0 before listening for the actual augment pick click.
                ctypes.windll.user32.GetAsyncKeyState(0x01)
            except Exception:
                pass
            self._active_aug_session = {
                "choices": choices, "stage": stage,
                "session_id": time.monotonic_ns(), "exited": False, "frozen": False,
                "last_hover_slot": None, "last_hover_ts": 0.0,
                "hover_slot": None, "hover_started_ts": 0.0,
                "last_stable_slot": None, "last_stable_ts": 0.0,
                "clicked_slot": None, "clicked_ts": 0.0, "click_locked": False,
                "last_reroll_click_ts": 0.0,
            }
        else:
            self._active_aug_session["choices"] = choices
        target = self._active_augment_target(catalog, scan=stabilized)
        comparison = compare_augments(
            catalog, choices, stage, target,
            bridge_academy=True, scan=stabilized, owned_augments=self.owned_augments,
            allowed_comps=self._active_allowed_comps(),
        )
        stabilized["augment_comparison"] = comparison
        self.last_augment_comparison = comparison
        self.quick_lookup.apply_board_scan(stabilized)
        self.quick_lookup_overlay.apply_board_scan(stabilized)
        if self.augment_dialog and self.augment_dialog.isVisible():
            names = [catalog.display_name(cid) if cid else "" for cid in choices]
            self.augment_dialog.apply_choices(names, stage)
        if restore:
            self.showNormal()
            self.raise_()
        self.set_status(f"海克斯识别完成（{elapsed:.0f}ms）· {comparison['action']}")
        debug.record("board.augment_detected", trigger=trigger, elapsed_ms=elapsed, stage=stage,
                     target=target, choices=choices, action=comparison["action"])
        self.update_overlay()
        return


    def _resolve_pending_augment_choice(self, stabilized):
        # Augment modal just closed -> prefer confirmed card-body click; if anti-cheat blocked
        # GetAsyncKeyState, fall back to a fresh stable card-body dwell (<= 2.2s before close).
        if self._active_aug_session is not None:
            sess = self._active_aug_session
            self._active_aug_session = None
            now_c = time.monotonic()
            choices = list(sess.get("choices") or [])
            valid_choices = [c for c in choices if c]
            exited = _augment_session_frozen(sess)
            c_slot = sess.get("clicked_slot")
            c_ts = float(sess.get("clicked_ts") or 0.0)
            click_fresh = (not exited and c_slot is not None and (now_c - c_ts) <= 25.0)
            s_slot = sess.get("last_stable_slot")
            s_ts = float(sess.get("last_stable_ts") or 0.0)
            stable_age = round(now_c - s_ts, 2) if s_slot is not None else None
            hover_fresh = (not exited and s_slot is not None and (now_c - s_ts) <= 2.2)

            pillar_now = [a for a in (stabilized.get("pillar_augments") or ()) if a]
            pillar_hit = next(
                ((idx, c) for idx, c in enumerate(choices) if c and c in pillar_now and c not in self.owned_augments),
                None,
            )

            picked = None
            picked_slot = None
            via = None
            if click_fresh and c_slot < len(choices) and choices[c_slot]:
                picked, picked_slot, via = choices[c_slot], c_slot, "click"
            elif self.session is None and not exited and pillar_hit is not None:
                picked_slot, picked = pillar_hit
                via = "pillar"
            elif self.session is None and (not exited) and (not click_fresh) and hover_fresh and s_slot < len(choices) and choices[s_slot]:
                picked, picked_slot, via = choices[s_slot], s_slot, "hover_at_close"

            if self.session and (picked in self._user_removed_augments or len(self.owned_augments) >= 4):
                picked = None
            if picked:
                self._pending_aug_pick = None
                if picked not in self.owned_augments:
                    self.owned_augments.append(picked)
                    if len(self.owned_augments) > 4:
                        self.owned_augments = self.owned_augments[-4:]
                    self.state.augments = list(self.owned_augments)
                    self._save_active_match_state()
                    self._last_auto_aug_round = {
                        "picked": picked, "choices": valid_choices, "stage": sess.get("stage"),
                        "ts": now_c, "via": via,
                    }
                    debug.record("augment.auto_captured", picked=picked, slot=picked_slot,
                                 via=via, hover_age=stable_age, choices=choices)
            else:
                if click_fresh:
                    debug.record("augment.auto_capture_unresolved_slot", slot=c_slot, choices=choices)
                else:
                    debug.record("augment.session_closed_unconfirmed", clicked_slot=c_slot,
                                 stable_slot=s_slot, hover_age=stable_age, choices=choices)
                if len(valid_choices) >= 2:
                    self._pending_aug_pick = {"choices": valid_choices, "stage": sess.get("stage"),
                                              "closed_at": now_c,
                                              "generation": int(getattr(self, "_augment_session_generation", 0))}
                    self._pillar_confirm_votes.clear()


    def _finalize_board_scan(self, stabilized, catalog, restore, elapsed, trigger):
        # Left augment pedestal 2D icon+color auto-sync (prep-only for new adds so away-board combat never captures opponent's pillar!)
        self._sync_pillar_augments(
            stabilized.get("pillar_augments") or [],
            catalog,
            in_combat=bool(stabilized.get("in_combat")),
            non_combat_evidence=isinstance(stabilized.get("in_combat"), bool),
        )
        # Fast augment burst probing when entering 2-1 / 3-2 / 4-2 so quick 5s picks are never missed by 5s polling.
        _AUG_ROUND_EXPECTED = {"2-1": 1, "3-2": 2, "4-2": 3}
        st_now_aug = str(stabilized.get("stage") or "")
        exp_augs = _AUG_ROUND_EXPECTED.get(st_now_aug)
        if exp_augs is not None and len(self.owned_augments) < exp_augs and self._active_aug_session is None:
            if self._aug_burst_stage != st_now_aug:
                self._aug_burst_stage = st_now_aug
                self._aug_round_burst_until = time.monotonic() + 15.0
        elif self._active_aug_session is not None or (exp_augs is not None and len(self.owned_augments) >= exp_augs):
            self._aug_round_burst_until = 0.0

        self.last_augment_comparison = None
        self.quick_lookup.apply_board_scan(stabilized)
        self.quick_lookup_overlay.apply_board_scan(stabilized)
        if restore:
            self.showNormal()
            self.raise_()
        raw_src = self.quick_lookup.source()
        src = raw_src if raw_src in ("metatft", "academy") else "metatft"
        goal = self.quick_lookup.goal()
        allowed = self._active_allowed_comps(src)
        eff_scan = self._with_manual_overrides(stabilized)
        raw_rec = recommend_directions(
            eff_scan, catalog, source=src, goal=goal, limit=3,
            owned_augments=self.owned_augments, excluded_comps=self.excluded_comps,
            allowed_comps=allowed,
        )
        rec = self.direction_stabilizer.apply(
            raw_rec, source=src, goal=goal, excluded_comps=self.excluded_comps,
            allowed_comps=allowed,
        )
        self.last_direction_result = rec
        self.last_direction_sig = (src, goal, tuple(self.owned_augments), tuple(sorted(self.excluded_comps)),
                                   tuple(sorted(allowed or ())),
                                   tuple(stabilized.get("shop_units") or ()),
                                   tuple(sorted(self.manual_owned_items.items())),
                                   tuple(sorted(self.manual_ignored_items)))
        self.last_board_direction_top = rec["candidates"][0]["id"] if rec["candidates"] else None
        top = rec["candidates"][0]["name"] if rec["candidates"] else "先保留过渡"
        target_name = None
        if self.state.target_comp:
            tc = find_comp(catalog, self.state.target_comp)
            target_name = tc["name"] if tc else None
        self.timeline.record(
            stabilized, catalog=catalog, target_comp=target_name, top_comp=top, owned_augments=self.owned_augments
        )
        self.set_status(f"盘面扫描完成（{elapsed:.0f}ms）· {rec['headline']}（首选：{top}）")
        debug.record("board.scan_completed", trigger=trigger, elapsed_ms=elapsed, stage=stabilized.get("stage"),
                     level=stabilized.get("level"), gold=stabilized.get("gold"), hud_raw=stabilized.get("hud_raw"),
                     aug_raw=stabilized.get("aug_raw") or None,
                     shop=[catalog.name(u) if u else None for u in (stabilized.get("shop_units") or [])],
                     shop_raw=stabilized.get("shop_raw"), shop_scores=stabilized.get("shop_scores"),
                     traits=len(stabilized.get("traits", [])),
                     rageblade_visible=stabilized.get('rageblade_visible'),
                     rageblade_carried=stabilized.get('rageblade_carried'),
                     equipped=len(stabilized.get("equipped_items", [])),
                     equipped_names=[catalog.name(i) for i in (stabilized.get("equipped_items") or [])],
                     inv_names=[catalog.name(i) for i in (stabilized.get("inventory_items") or [])],
                     top=top)
        self.update_overlay()


    def _build_board_overlay_payload(self):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            return None
        if not self.last_board_scan and not self.state.target_comp:
            return None
        age = max(0, int(time.monotonic() - self.last_board_scan_time)) if self.last_board_scan else 0
        raw_src = self.quick_lookup.source()
        src = raw_src if raw_src in ("metatft", "academy") else "metatft"
        goal = self.quick_lookup.goal()
        allowed = self._active_allowed_comps(src)
        cur_sig = (src, goal, tuple(self.owned_augments), tuple(sorted(self.excluded_comps)),
                   tuple(sorted(allowed or ())),
                   tuple((self.last_board_scan or {}).get("shop_units") or ()),
                   tuple(sorted(self.manual_owned_items.items())),
                   tuple(sorted(self.manual_ignored_items)))
        dir_override = self.last_direction_result if (self.last_direction_result and self.last_direction_sig == cur_sig) else None
        return build_overlay_payload(
            self._with_manual_overrides(self.last_board_scan or {}),
            catalog,
            source=src,
            goal=goal,
            target_comp=self.state.target_comp,
            owned_augments=self.owned_augments,
            excluded_comps=self.excluded_comps,
            allowed_comps=allowed,
            library=self.quick_lookup.library,
            age_seconds=age,
            force_list=self.overlay_force_list,
            direction_override=dir_override,
            prefs=self.overlay_prefs,
            last_auto_aug_round=self._last_auto_aug_round,
            pending_aug_pick=self._pending_aug_pick,
        )

    def _jev_runtime_enabled(self):
        """Single runtime gate for Jev memory sync and outbound advice."""
        return _pipeline_jev_runtime_enabled(getattr(self, 'jev', None), os.getenv('TDE_JEV'))

    def _sync_jev_memory(self, catalog, scan):
        """Update Jev-only match memory; never called unless Jev is enabled."""
        memory = getattr(self, 'match_memory', None)
        if not isinstance(memory, MatchMemory) or not QtApp._jev_runtime_enabled(self):
            return
        sync_jev_match_memory(
            memory, catalog, scan, owned_augments=self.owned_augments,
            target_comp=self.state.target_comp, excluded_comps=self.excluded_comps,
            find_comp=find_comp,
        )

    def update_overlay(self):
        if not self.overlay or self.closed:
            return
        session = getattr(self, "session", None)
        paused = bool(session and getattr(session, "paused", False))
        uncertain = bool(session and getattr(session, "uncertain", False))
        pipeline = _pipeline_for(self)
        pipeline.set_session_state(
            paused=paused, uncertain=uncertain,
            match_active=bool(session and getattr(session, "match", None)),
            phase=None,
        )
        _apply_jev_session_gate(getattr(self, "jev", None), paused=paused, uncertain=uncertain)
        index = self.window_picker.currentIndex()
        win_obj = self.windows[index] if 0 <= index < len(self.windows) else None
        active = bool(win_obj and capture.is_foreground(win_obj) and not paused)
        if active and self.overlay_manual_show:
            # Once the game window is in the foreground, hand visibility back to automatic tracking.
            self.overlay_manual_show = False
        hiding_for_capture = (
            self.capture_inflight
            and (not self.recording_mode)
            and getattr(self.overlay, "excluded_from_capture", False) is not True
        )
        should_show = bool((active or self.overlay_manual_show) and self.overlay_enabled and not hiding_for_capture)
        payload = self._build_board_overlay_payload()
        jev_gate_hit = False
        jev_dispatched = False
        if payload:
            last_scan = getattr(self, "last_board_scan", None)
            jev = getattr(self, "jev", None)
            last_scan_time = getattr(self, "last_board_scan_time", 0.0)
            live = bool(last_scan is not None and jev is not None
                        and getattr(jev, "live", None) is last_scan)
            scan_age = (time.monotonic() - last_scan_time) if last_scan is not None else None
            jev_decision = pipeline.decide_jev_trigger(
                runtime_enabled=QtApp._jev_runtime_enabled(self),
                uncertain=uncertain,
                paused=paused,
                should_show=should_show,
                active=active,
                has_match=bool(session and getattr(session, "match", None)),
                live_scan_matches=live,
                scan_age=scan_age,
            )
            if jev_decision.allowed:
                jev_gate_hit = True
                cat = self.ranking_catalog or self.catalog
                try:
                    target = find_comp(cat, self.state.target_comp) if self.state.target_comp else None
                    self._sync_jev_memory(cat, last_scan)
                    memory = getattr(self, 'match_memory', None)
                    tip = jev.advise(last_scan, payload, cat, self.owned_augments,
                                     self.quick_lookup.goal(), target,
                                     match_memory=memory)
                    jev_dispatched = bool(getattr(jev, 'last_dispatched', False))
                    if getattr(jev, 'blocked', False):
                        tip = ''
                        jev.visible = None
                    if tip and isinstance(memory, MatchMemory):
                        visible = getattr(jev, 'visible', None)
                        if (isinstance(visible, tuple) and len(visible) >= 2
                                and isinstance(visible[0], tuple)
                                and visible[0][-1] != memory.version()):
                            tip = ''
                    if jev.notice:
                        self.set_status(jev.notice)
                        jev.notice = ''
                    if tip:
                        payload = dict(payload, jev_tip=tip, signature=(payload.get('signature'), tip))
                except Exception as err:
                    debug.record('jev.disabled', error=type(err).__name__)
                    self.jev = None
            self.overlay.update_structured(payload, should_show, catalog=self.ranking_catalog or self.catalog)
            if self.shop_highlight:
                slots = list(payload.get("shop_highlight_slots") or []) if self.shop_highlight_enabled else []
                if self.collab_shop_highlight and self.active_collab_units and self.last_board_scan:
                    cat = self.ranking_catalog or self.catalog
                    existing_slots = {s.get("slot") for s in slots}
                    collab_set = set(self.active_collab_units)
                    for idx, uid in enumerate((self.last_board_scan.get("shop_units") or [])[:5]):
                        if uid and uid in collab_set and idx not in existing_slots:
                            slots.append({
                                "slot": idx,
                                "id": uid,
                                "name": f"♪{cat.name(uid)}" if cat else uid,
                                "priority": True,
                            })
                self.shop_highlight.update_highlights(
                    win_obj.handle if win_obj else None,
                    slots,
                    enabled=self.shop_highlight_enabled or self.collab_shop_highlight,
                    sound=self.shop_sound_enabled,
                    game_active=bool(active and self.overlay_enabled and not hiding_for_capture),
                    calibration=self._effective_calibration(),
                )
        else:
            cap = self.hotkey_config.get("capture", "F8")
            ql = self.hotkey_config.get("quick_lookup", "F7")
            hint = f"按 {cap} 扫描当前盘面，或在主界面锁定目标阵容 · 按 {ql} 隐藏"
            self.overlay.update(hint, should_show)
            if self.shop_highlight:
                self.shop_highlight.update_highlights(None, [], enabled=False, game_active=False)
        self._refresh_capture_protection_after_overlay_update(should_show)
        warning = getattr(self, "_capture_protection_warning", "")
        render_result = pipeline.render(
            rendered=bool(payload), should_show=should_show,
            jev_triggered=jev_gate_hit, jev_gate_hit=jev_gate_hit,
            jev_dispatched=jev_dispatched, warning=warning,
            payload_present=bool(payload),
        )
        try:
            self._last_pipeline_render = render_result
        except Exception:
            pass

    def _refresh_capture_protection_after_overlay_update(self, should_show):
        """Recompute per-window protection status after every overlay refresh/show attempt."""
        if getattr(self, "recording_mode", False):
            # Recording mode intentionally allows capture; preserve its own switch-failure warning.
            return
        failures = self._capture_failures()
        if should_show and self.overlay and not self.overlay.visible:
            visible = self._widget_visible(self.overlay)
            self._record_capture_failure(
                "悬浮窗", self.overlay, not visible,
                "" if not visible else "窗口隐藏后仍可见（isVisible=True）",
            )
            self._refresh_capture_protection_summary(announce=True)
            debug.record("overlay.capture_protection_show_failed")
            return
        had_warning = bool(getattr(self, "_capture_protection_warning", "")) or bool(failures)
        self._refresh_capture_protection_summary(
            announce=had_warning,
            clear_message="防截屏保护已全部恢复。",
        )

    def _sync_overlay_toggle(self, checked):
        self.overlay_toggle.blockSignals(True)
        self.overlay_toggle.setChecked(bool(checked))
        self.overlay_toggle.blockSignals(False)

    def _close_overlay(self):
        self.overlay_enabled = False
        self.overlay_manual_show = False
        self._sync_overlay_toggle(False)
        if self.overlay:
            self.overlay.hide_overlay()
        if self.shop_highlight:
            self.shop_highlight.update_highlights(None, [], enabled=False, game_active=False)
        ql = self.hotkey_config.get("quick_lookup", "F7")
        self.set_status(f"已隐藏小建议悬浮窗，按 {ql} 或点击顶部「小建议悬浮窗」可随时重新打开。")

    def overlay_toggled(self, checked):
        self.overlay_enabled = bool(checked)
        if self.overlay_enabled:
            if not self.overlay:
                self.overlay = self._create_overlay()
            self.overlay_manual_show = True
            ql = self.hotkey_config.get("quick_lookup", "F7")
            self.set_status(f"已显示小建议悬浮窗（按 {ql} 可随时显/隐，切入游戏后自动置顶防闪烁）。")
            self.update_overlay()
            warning = getattr(self, "_capture_protection_warning", "")
            if warning and self.overlay and not self.overlay.visible:
                self.set_status(warning)
        else:
            self.overlay_manual_show = False
            if self.overlay:
                self.overlay.hide_overlay()
            if self.shop_highlight:
                self.shop_highlight.update_highlights(None, [], enabled=False, game_active=False)
            ql = self.hotkey_config.get("quick_lookup", "F7")
            self.set_status(f"已隐藏小建议悬浮窗，按 {ql} 可随时重新显示。")

    def toggle_advice_overlay(self):
        """Toggle the compact in-game advice overlay via F7 / custom hotkey."""
        if not self.overlay:
            self.overlay = self._create_overlay()
        currently_shown = bool(self.overlay_enabled and self.overlay.visible)
        if currently_shown:
            self._close_overlay()
            return
        self.overlay_enabled = True
        self.overlay_manual_show = True
        self._sync_overlay_toggle(True)
        if self.overlay.collapsed:
            self.overlay.toggle_collapsed()
        self.update_overlay()
        warning = getattr(self, "_capture_protection_warning", "")
        if warning and self.overlay and not self.overlay.visible:
            self.set_status(warning)
            return
        ql = self.hotkey_config.get("quick_lookup", "F7")
        self.set_status(f"已呼出小建议悬浮窗（再按 {ql} 隐藏）。")

    def toggle_quick_lookup(self):
        self.toggle_advice_overlay()

    def show_comp_library(self, source="auto", initial_comp=None):
        catalog = self.ranking_catalog or self.catalog
        if not catalog or not initial_comp:
            return
        dlg = QtCompDetailDialog(
            catalog, initial_comp, source=source,
            select_target=self.set_target_comp, get_target=lambda: self.state.target_comp, parent=self,
        )
        dlg.exec()

    def show_augment_helper(self):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            self.set_status("请先加载当前赛季资料。")
            return
        if self.augment_dialog is None or not self.augment_dialog.isVisible():
            self.augment_dialog = QtAugmentHelperDialog(
                catalog, self.state.target_comp,
                on_target=self.set_target_comp,
                on_capture=lambda: self.scan_current_board(trigger="button"),
                on_pick_augment=self.record_owned_augment,
                get_scan=lambda: self.last_board_scan,
                get_owned_augments=lambda: list(self.owned_augments),
                parent=self,
            )
            self.augment_dialog.show()
        else:
            self.augment_dialog.raise_()
            self.augment_dialog.activateWindow()

    def _get_live_board_for_tools(self):
        scan = self.last_board_scan or {}
        units = list(scan.get("owned_units") or [])
        if not units:
            units = list(scan.get("board_units") or [])
        return {
            "units": units,
            "level": scan.get("level"),
            "stage": scan.get("stage"),
        }

    def _get_collab_state(self):
        return {
            "units": list(self.active_collab_units),
            "group_id": self.active_collab_group_id,
            "highlight": bool(self.collab_shop_highlight),
        }

    def _set_collab_highlight(self, units, enabled, group_id=None):
        self.active_collab_units = list(units or [])
        self.active_collab_group_id = group_id
        self.collab_shop_highlight = bool(enabled) and bool(self.active_collab_units)
        self._last_shop_fingerprint = None
        self.update_overlay()
        if self.collab_shop_highlight:
            gid = f"#{group_id} " if group_id else ""
            self.set_status(f"已开启本局 {gid}合奏牌商店穿透高亮（{len(self.active_collab_units)} 张合奏弈子）。")
        else:
            self.set_status("已关闭本局合奏牌商店高亮。")

    def show_s19_tools(self, initial_tab="smeech"):
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            self.set_status("请先加载当前赛季资料。")
            return
        if self.s19_tools_dialog is None or not self.s19_tools_dialog.isVisible():
            self.s19_tools_dialog = QtS19ToolsDialog(
                catalog,
                get_live_board=self._get_live_board_for_tools,
                get_collab_state=self._get_collab_state,
                on_set_collab_highlight=self._set_collab_highlight,
                on_copy_code=self.copy_team_code,
                get_target_comp=lambda: self.state.target_comp,
                on_lock_comp=self.set_overlay_lock_comp,
                initial_tab=initial_tab,
                parent=self,
            )
            self.s19_tools_dialog.show()
        else:
            self.s19_tools_dialog.tab_switch.set_value(initial_tab, emit=True)
            self.s19_tools_dialog.raise_()
            self.s19_tools_dialog.activateWindow()

    def show_timeline(self):
        QtTimelineDialog(self.timeline, parent=self).exec()

    def show_settings(self):
        self.pause_hotkeys()
        try:
            QtSettingsDialog(self, parent=self).exec()
        finally:
            self.resume_hotkeys()

    def show_calibration(self):
        QtCalibrationDialog(self, parent=self).exec()

    def show_diagnostics(self):
        QtDiagnosticsDialog(self, parent=self).exec()

    def show_welcome_guide(self, force=False):
        if not force and self.overlay_prefs.get("welcome_seen"):
            return
        dlg = QtWelcomeGuideDialog(
            self,
            on_open_calibration=self.show_calibration,
            on_open_pool=self.show_comp_pool,
            parent=self,
        )
        dlg.exec()
        if not self.overlay_prefs.get("welcome_seen"):
            self.overlay_prefs["welcome_seen"] = True
            self._persist_overlay_flags()

    def _maybe_show_welcome(self):
        if self.closed or not self.isVisible() or self.overlay_prefs.get("welcome_seen"):
            return
        self._welcome_dialog = QtWelcomeGuideDialog(
            self,
            on_open_calibration=self.show_calibration,
            on_open_pool=self.show_comp_pool,
            parent=self,
        )
        self._welcome_dialog.finished.connect(self._mark_welcome_seen)
        self._welcome_dialog.show()
        self._welcome_dialog.raise_()

    def _mark_welcome_seen(self):
        if not self.overlay_prefs.get("welcome_seen"):
            self.overlay_prefs["welcome_seen"] = True
            self._persist_overlay_flags()

    def _start_release_check(self):
        if self.closed:
            return
        context = copy_context()

        def run():
            info = check_latest_release()
            if info:
                self.release_check_results.put(info)

        threading.Thread(target=lambda: context.run(run), name="release.check", daemon=True).start()

    def drain_release_check(self):
        try:
            info = self.release_check_results.get_nowait()
        except queue.Empty:
            return
        if self.closed or not isinstance(info, dict):
            return
        tag = info.get("tag") or ""
        if tag:
            self._latest_release_info = dict(info)
            self._latest_release_url = info.get("url") or RELEASES_URL
            self.update_badge_btn.setText(f"★ 新版 {tag}")
            self.update_badge_btn.show()
            debug.record("release.update_available", latest=tag, current=APP_VERSION)

    def open_changelog_dialog(self, *, parent=None):
        if self.closed:
            return
        dlg = QtChangelogDialog(
            on_check_update=lambda: self.open_update_dialog(self._latest_release_info),
            parent=parent or self,
        )
        dlg.exec()

    def open_update_dialog(self, release_info=None, *, parent=None):
        if self.closed:
            return
        dlg = QtUpdateDialog(
            release_info=release_info,
            on_apply_and_quit=self._apply_update_and_quit,
            parent=parent or self,
        )
        self._update_dialog = dlg
        dlg.exec()

    def _apply_update_and_quit(self, script_path):
        from ..updater import is_frozen_portable, launch_updater_script
        debug.record("release.apply_update", script=str(script_path))
        launch_updater_script(script_path)
        self.close()
        app_inst = QApplication.instance()
        if app_inst is not None:
            QTimer.singleShot(120, app_inst.quit)
        if is_frozen_portable() and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            QTimer.singleShot(450, lambda: os._exit(0))

    def diagnostic_context(self):
        return {
            "state": self.state.to_dict(),
            "owned_augments": list(self.owned_augments),
            "excluded_comps": sorted(self.excluded_comps),
            "timeline_count": len(self.timeline.entries),
            "status": self.status_label.text(),
            "catalog": {k: v for k, v in self.catalog.pack.items() if k != "raw"} if self.catalog else None,
        }

    def comp_update_tick(self):
        if self.closed or not self.ranking_catalog or self.comp_update_running:
            return
        self.set_update_status(self.comp_updater.describe(self.ranking_catalog))
        if self.comp_updater.due(self.ranking_catalog):
            self.update_comp_rankings(manual=False)

    def update_comp_rankings(self, manual=False):
        if not self.ranking_catalog or self.closed or self.comp_update_running:
            return
        catalog = self.ranking_catalog
        self.comp_update_running = True
        self.set_update_status("正在后台更新公开榜单 · 保留现有资料，不调用模型API…")
        context = copy_context()

        def run():
            try:
                result = self.comp_updater.run(catalog, force=manual)
                self.comp_update_results.put((catalog.snapshot, result, None))
            except Exception as err:
                self.comp_update_results.put((catalog.snapshot, None, str(err)))

        threading.Thread(target=lambda: context.run(run), name="library.daily_update", daemon=True).start()

    def drain_comp_updates(self):
        try:
            prev_snap, result, error = self.comp_update_results.get_nowait()
        except queue.Empty:
            return
        self.comp_update_running = False
        if error:
            self.set_update_status(self.comp_updater.describe(self.ranking_catalog) + " · " + error)
            return
        if not result or result.status != "updated":
            suffix = " · 另一个助手窗口正在更新" if (result and result.status == "locked") else ""
            self.set_update_status(self.comp_updater.describe(self.ranking_catalog) + suffix)
            return
        if not self.ranking_catalog or self.ranking_catalog.snapshot != prev_snap:
            return
        upgraded = self.catalog and (result.catalog.patch != self.catalog.patch or result.catalog.version != self.catalog.version)
        self.ranking_catalog = result.catalog
        if upgraded and not self.busy:
            self.set_catalog(result.catalog)
            self.set_update_status(self.comp_updater.describe(self.ranking_catalog) + f" · 已自动升级至 {result.catalog.patch}")
            return
        self.set_update_status(self.comp_updater.describe(self.ranking_catalog) + " · 已更新至最新公开榜单")
        self.quick_lookup.offer_catalog(result.catalog)
        self.quick_lookup_overlay.offer_catalog(result.catalog)

    def drain(self):
        try:
            while True:
                scan, catalog, generation, restore, trigger, error = self.board_scan_results.get_nowait()
                self.board_scan_busy = False
                self._set_busy_bar(False)
                if generation != self.capture_generation or self.closed:
                    continue
                if error:
                    self._pillar_confirm_votes.clear()
                    err_msg, _, err_tb = str(error).partition(" || ")
                    if restore:
                        self.showNormal()
                    if trigger != "auto":
                        self.set_status("盘面扫描未完成：" + err_msg)
                    debug.record("board.scan_failed", trigger=trigger, reason=err_msg, tb=err_tb or None)
                elif scan:
                    self._apply_board_scan(scan, catalog, restore, trigger)
        except queue.Empty:
            pass

        if self.hotkey is not None:
            try:
                for _ in range(8):
                    event = self.hotkey.events.get_nowait()
                    if event["event"] == "capture":
                        self.scan_current_board(trigger="hotkey")
                    elif event["event"] == "quick_lookup":
                        self.toggle_advice_overlay()
                    elif event["event"] == "quick_lookup_unavailable":
                        ql = self.hotkey_config.get("quick_lookup", "F7")
                        self.set_status(f"{ql} 不可用，可在「设置」更换快捷键或点击顶部「小建议悬浮窗」。")
            except queue.Empty:
                pass

        self.drain_shop_scan()
        self.drain_aug_reroll_scan()
        self._drain_pillar_checks()
        self.drain_comp_updates()
        self.drain_asset_sync()
        self.drain_release_check()
        self.update_overlay()

    def _probe_pillar(self, pending, clock):
        from ..augment_pillar import PILLAR_BOX
        idx = self.window_picker.currentIndex()
        win = self.windows[idx] if 0 <= idx < len(self.windows) else None
        pillar = getattr(self.board_scanner, 'pillar', None)
        if (not win or not win.standalone or not capture.is_foreground(win)
                or not pillar or not pillar.ready or self._pillar_busy or self.shop_scan_busy
                or clock < self._next_pillar_check):
            return
        self._pillar_busy = True
        self._next_pillar_check = clock + .8
        generation = self.capture_generation
        stage, choices = pending['stage'], set(pending['choices'])

        def run():
            result = None
            try:
                # Capture a full client frame once so both the pedestal strip and the same-frame
                # combat/prep evidence (enemy health bars) describe the exact same moment.
                frame, size = self.game_frames.foreground_strip(win, (0.0, 0.0, 1.0, 1.0))
                if frame is not None and size:
                    in_combat = bool(has_enemy_healthbars(frame))
                    box = tuple(round(f * s) for f, s in zip(PILLAR_BOX, (size[0], size[1], size[0], size[1])))
                    strip = frame.crop(box)
                    result = pillar.read(strip, client_size=size, stage=stage, prefer_ids=choices)
                    if isinstance(result, dict):
                        result['in_combat'] = in_combat
                        result['same_frame_non_combat'] = not in_combat
                        result['frame_ok'] = True
                    else:
                        result = None
            except Exception as exc:
                result = None
                debug.record('augment.probe_failed', error=type(exc).__name__)
            finally:
                self._pillar_results.put((generation, pending, win, result))
        try:
            threading.Thread(target=run, name='augment.pillar', daemon=True).start()
        except Exception as exc:
            self._pillar_busy = False
            self._pillar_confirm_votes.clear()
            debug.record('augment.probe_failed', error=type(exc).__name__)

    def _drain_pillar_checks(self):
        if self._pillar_results.empty():
            return
        generation, pending, win, result = self._pillar_results.get_nowait()
        self._pillar_busy = False
        session = getattr(self, 'session', None)
        if self.closed or generation != self.capture_generation:
            self._pillar_confirm_votes.clear()
            return
        if pending is not self._pending_aug_pick:
            return
        pending_generation = pending.get('generation') if isinstance(pending, dict) else None
        if (pending_generation is not None
                and pending_generation != int(getattr(self, '_augment_session_generation', 0))):
            self._pillar_confirm_votes.clear()
            return
        if not isinstance(result, dict) or result.get('frame_ok') is not True:
            # Probe exception / empty frame / missing evidence must break any vote streak.
            self._pillar_confirm_votes.clear()
            return
        if ((session and session.paused) or self._active_aug_session
                or not capture.is_foreground(win)):
            self._pillar_confirm_votes.clear()
            return
        same_frame_non_combat = (
            result.get('same_frame_non_combat') is True and result.get('in_combat') is False
        )
        if not same_frame_non_combat:
            self._pillar_confirm_votes.clear()
            return
        self._sync_pillar_augments(
            result.get('augments') or [], self.catalog,
            probe_slots=result.get('slots') or [],
            in_combat=False,
            non_combat_evidence=True,
        )

    def _sync_pillar_augments(self, pillar_augs, catalog, *, probe_slots=None, in_combat=False,
                              non_combat_evidence=False):
        """Confirm and merge left-pedestal 2D-matched augments into owned_augments.

        In the standalone TW session, a pedestal can only confirm an unresolved pick from the
        actual modal. During away-board combat, unseen augments are never appended while
        `in_combat=True`, and standard matches cap pillar auto-appends at 3 augments unless the
        augment appeared in a live modal roll.
        """
        if getattr(self, 'session', None) is not None:
            # In the standalone client, unrelated emblems often look like pillar icons.
            # A pedestal can only confirm an unresolved pick from the actual modal.
            pending = self._pending_aug_pick or {}
            if not pending:
                self._pillar_confirm_votes.clear()
                return
            pending_generation = pending.get('generation') if isinstance(pending, dict) else None
            if (pending_generation is not None
                    and pending_generation != int(getattr(self, '_augment_session_generation', 0))):
                self._pillar_confirm_votes.clear()
                self._pending_aug_pick = None
                return
            current = self.last_board_scan or {}
            # Keep an unresolved pick eligible across the stage boundary (e.g. icons appear
            # again on the next prep frame) but never beyond the bounded confirmation window.
            if not pending.get('stage'):
                self._pillar_confirm_votes.clear()
                return
            age = _pending_age(pending)
            if age is None or age > _PENDING_AUG_CONFIRM_WINDOW_S:
                self._pillar_confirm_votes.clear()
                return
            if in_combat or not non_combat_evidence:
                self._pillar_confirm_votes.clear()
                return
            candidates = set(pending.get('choices', ()))
            matches = offered_matches(pillar_augs or (), candidates,
                                      set(self.owned_augments) | self._user_removed_augments)
            slots = probe_slots if probe_slots is not None else current.get('pillar_slots') or []
            debug.record('augment.confirm_check', stage=pending['stage'], candidates=sorted(candidates),
                         matches=sorted(matches), source='strip' if probe_slots is not None else 'board',
                         icons=[(s.get('id'), s.get('score'), s.get('margin')) for s in slots])
            if len(matches) != 1:
                self._pillar_confirm_votes.clear()
                return
            aid = matches.pop()
            count = self._pillar_confirm_votes.get(aid, 0) + 1
            self._pillar_confirm_votes = {aid: count}
            if count >= 2 and len(self.owned_augments) < 4:
                self.owned_augments.append(aid)
                self._last_auto_aug_round = dict(pending, picked=aid, via='pillar', ts=time.monotonic())
                self._pending_aug_pick = None
                self._pillar_confirm_votes.clear()
                self.state.augments = list(self.owned_augments)
                self._save_active_match_state()
                self.last_direction_sig = None
                debug.record('augment.pillar_confirmed', picked=aid,
                             delay_s=round(age, 2) if age is not None else None)
            return
        if not pillar_augs or not catalog:
            return
        seen_now = set(pillar_augs)
        for old_id in list(self._pillar_confirm_votes):
            if old_id not in seen_now:
                del self._pillar_confirm_votes[old_id]

        def _base_family(aid: str) -> str:
            import re as _re
            return _re.sub(r"(?:PlusPlus|Plus|Prismatic|Gold|Prism|Silver|III|II|I|_)+$", "", str(aid or ""))

        changed = False
        for aid in pillar_augs:
            if not aid or aid in self._user_removed_augments:
                continue
            in_recent_modal = aid in self._recent_modal_choices
            # Never vote/append completely unseen augments during combat (away-board opponent pedestal!).
            if in_combat and not in_recent_modal and aid not in self.owned_augments:
                fam_c = _base_family(aid)
                has_same_fam = any(_base_family(old) == fam_c for old in self.owned_augments)
                if not has_same_fam:
                    continue
            self._pillar_confirm_votes[aid] = self._pillar_confirm_votes.get(aid, 0) + 1
            needed = 1 if in_recent_modal else 2
            if self._pillar_confirm_votes[aid] < needed:
                continue
            if aid in self.owned_augments:
                continue
            fam = _base_family(aid)
            existing_fam_idx = next(
                (i for i, old in enumerate(self.owned_augments) if _base_family(old) == fam),
                None,
            )
            if existing_fam_idx is not None:
                old_id = self.owned_augments[existing_fam_idx]
                self.owned_augments[existing_fam_idx] = aid
                debug.record("augment.pillar_tier_corrected", old=old_id, new=aid)
                changed = True
            elif (
                isinstance(self._last_auto_aug_round, dict)
                and self._last_auto_aug_round.get("via") == "hover_at_close"
                and any(_base_family(c) == fam for c in (self._last_auto_aug_round.get("choices") or ()))
                and self._last_auto_aug_round.get("picked") in self.owned_augments
                and self._last_auto_aug_round.get("picked") != aid
            ):
                wrong_id = self._last_auto_aug_round["picked"]
                w_idx = self.owned_augments.index(wrong_id)
                self.owned_augments[w_idx] = aid
                self._last_auto_aug_round = {**self._last_auto_aug_round, "picked": aid, "via": "pillar"}
                debug.record("augment.pillar_replaced_hover", old=wrong_id, new=aid, owned=list(self.owned_augments))
                changed = True
            else:
                # Standard TFT has 3 augment slots; only allow a 4th via pillar if confirmed from a live modal choice.
                max_slots = 4 if in_recent_modal else 3
                if (not in_combat or in_recent_modal) and len(self.owned_augments) < max_slots:
                    self.owned_augments.append(aid)
                    debug.record("augment.pillar_synced", added=aid, owned=list(self.owned_augments))
                    changed = True
        if changed:
            self._pending_aug_pick = None
            self.state.augments = list(self.owned_augments)
            self._save_active_match_state()
            self.last_direction_sig = None

    def shop_tick(self):
        """Track shop changes for Stage 1 openers, locked comps, collab highlights, and augment hover."""
        session = getattr(self, "session", None)
        paused = bool(session and getattr(session, "paused", False))
        uncertain = bool(session and getattr(session, "uncertain", False))
        pipeline = _pipeline_for(self)
        if self.closed or not pipeline.capture_allowed(paused=paused, uncertain=uncertain, mark=False):
            return
        # Passively track which augment card the cursor hovers over while the 3-augment screen is open.
        if self._active_aug_session is not None:
            idx = self.window_picker.currentIndex()
            win_obj = self.windows[idx] if 0 <= idx < len(self.windows) else None
            if win_obj and capture.is_foreground(win_obj):
                self._sample_augment_cursor_slot(win_obj)
        if self.shop_scan_busy or self.board_scan_busy or self.busy or not self.overlay_enabled:
            return
        stage = str((self.last_board_scan or {}).get("stage") or "")
        opener_on = bool(self.overlay_prefs.get("opener_enabled", True)) and any(
            self.overlay_prefs.get(k, True) for k in ("opener_pair", "opener_econ", "opener_holder", "opener_frontline")
        )
        want_highlight = bool(
            (self.shop_highlight_enabled and (
                self.state.target_comp
                or (opener_on and stage.startswith("1-"))
                or (self.last_board_direction_top and stage and not stage.startswith("1-"))
            ))
            or self.collab_shop_highlight
        )
        # Keep lightweight fingerprint-gated shop tracking alive throughout Stages 1-3 even before comp lock,
        # so fast early-game purchases update match_bought_counts & armory triggers in 0.3s (zero visual side-effects).
        track_early_shop = bool(
            self.auto_board_scan and (not stage or stage.startswith(("1-", "2-", "3-")))
        )
        if not want_highlight and not track_early_shop:
            return
        catalog = self.ranking_catalog or self.catalog
        if not catalog:
            return
        index = self.window_picker.currentIndex()
        win_obj = self.windows[index] if 0 <= index < len(self.windows) else None
        if not win_obj or not capture.is_foreground(win_obj):
            return

        cal = load_calibration()
        shop_dy = cal["shop_dy"]
        # Capture lower card artwork + bottom name bar so buying/rolling even 1 card triggers an immediate diff.
        rel_box = (0.18, max(0.0, 0.875 + shop_dy), 0.82, min(1.0, 0.998 + shop_dy))

        self.shop_scan_busy = True
        generation = self.capture_generation
        context = copy_context()
        previous_fp = self._last_shop_fingerprint
        retry = bool(pipeline.shop_retry_pending or getattr(self, "_shop_retry", False))
        if retry:
            # Consume the one-time empty-shop bypass before dispatching the worker.
            pipeline.consume_shop_retry()
            self._shop_retry = False
        grab = (self.game_frames.foreground_strip if getattr(win_obj, 'standalone', False)
                else capture.capture_subrect)

        def run():
            result = (None, None, None, 0.0, generation, None, None)
            try:
                strip, dimensions = grab(win_obj, rel_box)
                if strip is None or not dimensions:
                    return
                fp = np.asarray(strip.convert('L').resize((80, 10)), dtype=np.int16)
                if not retry and previous_fp is not None and previous_fp.shape == fp.shape:
                    diff = np.abs(fp - previous_fp).reshape(10, 5, 16)
                    if diff.mean(axis=(0, 2)).max() < 2.2:
                        return
                res = self._get_board_scanner(catalog).scan_shop_strip(
                    strip, dimensions, rel_box, calibration=cal,
                )
                result = (res['shop_units'], res['shop_raw'], fp, res['elapsed_ms'],
                          generation, None, res.get('shop_upgrade_ready'))
            except Exception as err:
                result = (None, None, None, 0.0, generation, str(err), None)
            finally:
                self.shop_scan_results.put(result)

        threading.Thread(target=lambda: context.run(run), name="shop.quick_scan", daemon=True).start()

    def _trigger_armory_scan(self):
        if self.closed or self.board_scan_busy or self.busy or not self.auto_board_scan:
            return
        self.last_auto_board_attempt = time.monotonic()
        self.scan_current_board(trigger="auto")

    def drain_shop_scan(self):
        try:
            while True:
                item_tuple = self.shop_scan_results.get_nowait()
                self.shop_scan_busy = False
                payload = validate_shop_scan_result(item_tuple)
                if payload is None:
                    # Malformed queue entry: drop without touching fingerprint, board or retry budget.
                    continue
                if (payload.generation != self.capture_generation or self.closed
                        or payload.error or payload.shop_units is None):
                    continue
                shop_units = list(payload.shop_units)
                shop_raw = list(payload.shop_raw)
                shop_upgrade_ready = payload.shop_upgrade_ready
                fp = payload.fingerprint
                self._last_shop_fingerprint = fp
                self.detected_layout = payload.layout
                real_shop_count = sum(1 for u in shop_units if u)
                prev_real_count = 0
                # Retry a transient blank once, even with an unchanged fingerprint (pipeline-verified).
                previous = (self.last_board_scan or {}).get('shop_units') or []
                session = getattr(self, 'session', None)
                shop_decision = _pipeline_for(self).verify_shop_ocr(
                    shop_units, previous, session_active=bool(session))
                self._shop_retry = shop_decision.retry_allowed
                if self.last_board_scan is None:
                    self.last_board_scan = {
                        "stage": None, "level": None, "gold": None,
                        "traits": [], "equipped_items": [], "inventory_items": [],
                        "inventory_components": {}, "recap_units": [],
                        "shop_units": list(shop_units),
                        "layout": "pvp",
                    }
                    self.last_board_scan_time = time.monotonic()
                    changed = True
                else:
                    prev = list(self.last_board_scan.get("shop_units") or [])
                    prev_real_count = sum(1 for u in prev if u)
                    changed = (prev != list(shop_units))
                    jev = getattr(self, 'jev', None)
                    if jev and (changed or (jev.review and list(shop_raw) != self.last_board_scan.get('shop_raw'))):
                        jev.review = jev.last_crop_key = None
                    self.last_board_scan["shop_units"] = list(shop_units)
                    self.last_board_scan["layout"] = "pvp"
                # Only count real champion shop updates as active D-rolling (never combat VFX / hover / anvil flicker).
                if changed and real_shop_count >= 1:
                    self._last_shop_activity_ts = time.monotonic()
                # Instant Armory exit: once the normal shop (>=3 champions) reappears, close stale armory view immediately!
                if real_shop_count >= 3 and (
                    self.last_board_scan.get("armory_choices") or self.last_board_scan.get("artifact_choices")
                ):
                    self.last_board_scan.pop("armory_choices", None)
                    self.last_board_scan.pop("armory_kind", None)
                    self.last_board_scan.pop("artifact_choices", None)
                    changed = True
                # Instant Armory trigger:
                # 1) Normal shop suddenly vanishes into armory cards / non-champion labels (prev_real_count >= 2 -> 0)
                # 2) Direct Augment -> Armory transition (e.g. picking Radiant Relic / Portable Forge opens a 4/5-choice
                #    armory immediately while prev_real_count was already 0, producing >=2 fresh CJK item labels).
                if (
                    real_shop_count == 0
                    and not self.board_scan_busy
                    and not self.last_board_scan.get("armory_choices")
                ):
                    cjk_labels = sum(
                        1 for t in (shop_raw or ())
                        if isinstance(t, str) and sum("\u4e00" <= ch <= "\u9fff" for ch in t) >= 2
                    )
                    non_empty_raw = sum(
                        1 for t in (shop_raw or ())
                        if isinstance(t, str) and t.strip()
                    )
                    raw_sig = tuple(str(t or "").strip() for t in (shop_raw or ()))
                    prev_raw_sig = getattr(self, "_last_armory_raw_sig", None)
                    from_shop = prev_real_count >= 2 and (cjk_labels >= 2 or non_empty_raw >= 2)
                    from_augment_modal = prev_real_count == 0 and cjk_labels >= 2 and raw_sig != prev_raw_sig
                    now_ts = time.monotonic()
                    if (from_shop or from_augment_modal) and (now_ts - self._last_armory_trigger_ts) >= 1.8:
                        self._last_armory_trigger_ts = now_ts
                        self._last_armory_raw_sig = raw_sig
                        QTimer.singleShot(150, self._trigger_armory_scan)
                self._track_stage1_shop_purchases(self.last_board_scan.get("stage"), shop_units)
                bought_before = getattr(self, "match_bought_counts", None)
                prev_bought = dict(bought_before) if isinstance(bought_before, dict) else {}
                stars_changed = self._track_match_shop_purchases(shop_units, shop_upgrade_ready)
                self._inject_unit_star_overrides(self.last_board_scan)
                bought_after = getattr(self, "match_bought_counts", None)
                cur_bought = dict(bought_after) if isinstance(bought_after, dict) else {}
                if stars_changed or cur_bought != prev_bought:
                    changed = True
                    cur_stg = str((self.last_board_scan or {}).get("stage") or "")
                    if not cur_stg or cur_stg.startswith(("1-", "2-", "3-")):
                        self.last_direction_sig = None
                self._record_unlocked_champions({"shop_units": shop_units})
                if self.unlocked_champions:
                    self.last_board_scan["unlocked_units"] = sorted(self.unlocked_champions)
                if self.stage1_bought_counts and str(self.last_board_scan.get("stage") or "").startswith("1-"):
                    self.last_board_scan["stage1_owned_counts"] = dict(self.stage1_bought_counts)
                if changed:
                    self._last_shop_activity_ts = time.monotonic()
                    cat = self.ranking_catalog or self.catalog
                    debug.record(
                        "shop.quick_scan",
                        elapsed_ms=payload.elapsed,
                        layout=self.detected_layout,
                        shop=[cat.name(u) if (u and cat) else None for u in shop_units],
                        raw=shop_raw,
                    )
        except queue.Empty:
            pass

    def _poll_session(self):
        tracker = self.session
        previous, was_paused = tracker.match, tracker.paused
        prev_epoch = getattr(tracker, 'match_epoch', None)
        tracker.poll()
        pipeline = _pipeline_for(self)
        decision = pipeline.apply_session_change(
            previous, was_paused, prev_epoch,
            tracker.match, tracker.paused,
            getattr(tracker, 'match_epoch', None),
            bool(getattr(tracker, 'uncertain', False)),
        )
        if decision is None:
            return
        jev = getattr(self, 'jev', None)
        if jev is not None:
            if decision.reset_budget:
                reset = getattr(jev, 'reset', None)
                if callable(reset):
                    reset()
            if decision.paused or decision.uncertain:
                _apply_jev_session_gate(
                    jev, paused=decision.paused, uncertain=decision.uncertain)
            else:
                _apply_jev_session_gate(jev, paused=False, uncertain=False)
                invalidate = getattr(jev, 'invalidate', None)
                if not decision.reset_budget and decision.invalidate_jev and callable(invalidate):
                    invalidate()
        memory = getattr(self, 'match_memory', None)
        if isinstance(memory, MatchMemory):
            if decision.begin_memory:
                memory.begin_match()
            elif decision.invalidate_memory:
                memory.invalidate()
        if decision.new_match:
            self._new_match_epoch_applied = True
        debug.record('session.phase', phase=tracker.phase, paused=tracker.paused)
        if decision.bump_generation:
            self.capture_generation += 1
            self.game_frames.close()
        if decision.reset_shop_retry:
            self._shop_retry = False
            pipeline.reset_shop_retry()
        if decision.uncertain_in_match:
            # Log unavailable while a match is still known: keep board/match context
            # but stay paused so no requests are sent until the log recovers.
            self.set_status(decision.status)
        elif decision.paused:
            # Keep the timeline available for review until the next game starts.
            if decision.save_active_state:
                self._save_active_match_state()
            if decision.set_lobby_gap:
                self._saw_lobby_gap = True
            if decision.clear_scan:
                self.clear_board_scan()
            if decision.status:
                self.set_status(decision.status)
        elif decision.reset_progress:
            self._reset_match_progress(reason='auto_new_match')
            if decision.clear_scan:
                self.clear_board_scan()
            if decision.reset_auto_attempt:
                self.last_auto_board_attempt = 0.0
        self._new_match_epoch_applied = False

    def auto_tick(self):
        if self.closed:
            return
        if self.session:
            self._poll_session()
            if getattr(self.session, "paused", False) or getattr(self.session, "uncertain", False):
                return
        clock = time.monotonic()
        stream = self.game_frames
        if stream.target and not self.board_scan_busy and (
                clock - stream.last_request > 10 or not capture.is_foreground(stream.target)):
            stream.close()
        if not self.closed and clock - self._last_window_refresh >= 3.0:
            idx = self.window_picker.currentIndex()
            win_obj = self.windows[idx] if 0 <= idx < len(self.windows) else None
            if win_obj is not None and not capture.is_alive(win_obj):
                self._saw_lobby_gap = True
            need_refresh = bool(idx < 0 or (win_obj is not None and not capture.is_alive(win_obj)))
            if not need_refresh and win_obj is not None and not capture.is_foreground(win_obj):
                # If another real TFT game window is now in the foreground (or current selection was a non-game window),
                # automatically reattach without forcing the player to open the main window dropdown.
                fg = capture.foreground_handle()
                if fg and fg != win_obj.handle:
                    avail = [w for w in capture.windows() if not w.title.startswith(ASSISTANT_TITLES)]
                    if any(w.handle == fg and capture.is_likely_game_window(w) for w in avail):
                        need_refresh = True
            if need_refresh:
                self._last_window_refresh = clock
                self.refresh_windows()
        cur_stage = str((self.last_board_scan or {}).get("stage") or "")
        in_artifact_modal = bool(
            (self.last_board_scan or {}).get("armory_choices")
            or (self.last_board_scan or {}).get("artifact_choices")
        )
        pending = self._pending_aug_pick or {}
        if isinstance(pending, dict):
            pending_generation = pending.get('generation')
            if (pending_generation is not None
                    and pending_generation != int(getattr(self, '_augment_session_generation', 0))):
                self._pending_aug_pick = None
                self._pillar_confirm_votes.clear()
                pending = {}
        age = _pending_age(pending, now=clock)
        awaiting = bool(
            self.session and isinstance(pending, dict) and pending.get('stage')
            and age is not None and age <= _PENDING_AUG_CONFIRM_WINDOW_S
            and _pending_confirmation_choices(pending, now=clock)
        )
        confirming = bool(awaiting and age is not None and age < 10)
        in_aug_burst = bool(clock < getattr(self, "_aug_round_burst_until", 0.0))
        scan_interval = decide_scan_interval(
            confirming=confirming, active_aug_session=self._active_aug_session,
            in_artifact_modal=in_artifact_modal, in_aug_burst=in_aug_burst,
            empty_scan_streak=self._empty_scan_streak, stage=cur_stage,
        )
        if (self.auto_board_scan and not self.board_scan_busy and not self.busy
                and clock - self.last_auto_board_attempt >= scan_interval):
            # Yield briefly to active D-rolling so 5s scans never stall shop highlights,
            # but NEVER yield during an armory/confirmation modal or augment burst window or starve full scans past 6s!
            if (
                not confirming
                and self._active_aug_session is None
                and not in_artifact_modal
                and not in_aug_burst
                and (clock - self._last_shop_activity_ts) < 2.0
                and (clock - self.last_board_scan_time) < 6.0
            ):
                return
            self.last_auto_board_attempt = clock
            self.scan_current_board(trigger="auto")
        elif (awaiting and self.auto_board_scan and not self.board_scan_busy and not self.busy
              and not self._active_aug_session):
            self._probe_pillar(pending, clock)

    def _reset_match_progress(self, reason="user_new_match"):
        """Reset per-match state (target comp, owned augments, excluded comps, collab, timeline)."""
        skip_epoch_invalidate = bool(getattr(self, '_new_match_epoch_applied', False))
        self._new_match_epoch_applied = False
        if not skip_epoch_invalidate:
            jev = getattr(self, 'jev', None)
            if jev is not None:
                invalidate = getattr(jev, 'invalidate', None)
                if callable(invalidate):
                    invalidate()
            memory = getattr(self, 'match_memory', None)
            if isinstance(memory, MatchMemory):
                memory.invalidate()
        self.state = GameState(season=self.catalog.season, patch=self.catalog.patch,
                               catalog_snapshot=self.catalog.snapshot) if self.catalog else GameState()
        self.owned_augments = []
        self._aug_round_burst_until = 0.0
        self._aug_burst_stage = None
        self.unlocked_champions.clear()
        self.gwen_salvage_encounter = False
        self.excluded_comps.clear()
        self.active_collab_units = []
        self.active_collab_group_id = None
        self.collab_shop_highlight = False
        self.detected_layout = "pvp"
        self.timeline.clear()
        self.overlay_force_list = False
        self.saved_target = None
        self.save_strategy()
        self.last_board_direction_top = None
        self.last_direction_result = None
        self.last_direction_sig = None
        self.scan_stabilizer.reset()
        self.direction_stabilizer.reset()
        self._match_peak_stage = None
        self._match_peak_level = None
        self.stage1_bought_counts.clear()
        self._prev_stage1_shop = None
        self._stage1_counted_slots.clear()
        self.match_bought_counts.clear()
        self.external_unit_copies.clear()
        self.inferred_unit_stars.clear()
        self.manual_unit_stars.clear()
        self._prev_match_shop = None
        self._prev_match_upgrade_slots = [False] * 5
        self._match_counted_slots.clear()
        self.manual_owned_items.clear()
        self.manual_ignored_items.clear()
        self._active_aug_session = None
        self._last_auto_aug_round = None
        self._pending_aug_pick = None
        self._pillar_confirm_votes.clear()
        self._augment_view_exited_stage = None
        self._augment_view_exit_version = int(getattr(self, "_augment_view_exit_version", 0)) + 1
        self._augment_session_generation = int(getattr(self, "_augment_session_generation", 0)) + 1
        self._user_removed_augments.clear()
        self._recent_modal_choices.clear()
        self._pvp_confirmed_count = 0
        self._last_shop_activity_ts = 0.0
        self._last_armory_trigger_ts = 0.0
        self._empty_scan_streak = 0
        self._saw_lobby_gap = False
        self._pending_new_match_streak = 0
        self._pending_new_hwnd = False
        self._pending_scout_ts = 0.0
        self._save_active_match_state()
        self.last_augment_comparison = None
        self._last_shop_fingerprint = None
        self._shop_retry = False
        _pipeline_for(self).reset_shop_retry()
        if self.shop_highlight:
            self.shop_highlight.update_highlights(None, [], enabled=False, game_active=False)
        self.quick_lookup.refresh_target()
        self.quick_lookup_overlay.panel.refresh_target()
        if reason in ("auto_new_match", "new_game_window"):
            self.set_status("检测到新对局开始，已自动解锁上局锁阵并重置本局状态。")
        if debug.get_log():
            debug.get_log().new_match(reason)

    def new_state(self):
        self.capture_generation += 1
        self._reset_match_progress(reason="user_new_match")
        self.clear_board_scan()
        self.set_status("已开始新对局，已清空上次盘面、海克斯记录、同行排除、复盘时间线与目标阵容。")

    def closeEvent(self, event):
        self.closed = True
        self.game_frames.shutdown()
        self._drain_timer.stop()
        self._auto_timer.stop()
        self._shop_timer.stop()
        self._aug_cursor_timer.stop()
        self._update_timer.stop()
        self.capture_generation += 1
        if self.hotkey is not None:
            self.hotkey.close()
        if self.overlay:
            self.overlay.close_overlay()
        if self.shop_highlight:
            self.shop_highlight.close()
        if self.augment_dialog:
            self.augment_dialog.close()
        if self.s19_tools_dialog:
            self.s19_tools_dialog.close()
        self.quick_lookup_overlay.deleteLater()
        debug.record("app.closing", state=self.state.to_dict())
        super().closeEvent(event)
        QApplication.quit()


def main(resume=None, auto_capture=False):
    guard = SingleInstanceGuard()
    if not guard.acquire():
        activate_existing_window(ui_text("云顶决策助手"))
        recorder = debug.get_log()
        if recorder:
            debug.record("app.duplicate_instance_blocked")
            recorder.close()
        return

    recorder = debug.get_log() or debug.configure(DATA / "logs")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass
    set_windows_app_id()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setWindowIcon(app_icon())
    app.setStyleSheet(APP_QSS)
    session = None
    if os.getenv('TDE_TW') == '1':
        from ..tw_session import SessionTracker
        session = SessionTracker()
    window = QtApp(resume=resume, auto_capture=auto_capture, session=session)
    if session and session.match and session.match == os.getenv('TDE_TW_RESUME_MATCH'):
        target = os.getenv('TDE_TW_RESUME_TARGET')
        if target:
            window.set_target_comp(target)
    if os.getenv('TDE_TW_MINIMIZED') == '1':
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        window.showMinimized()
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
    else:
        window.show()
    try:
        app.exec()
    finally:
        debug.record("app.stopped")
        recorder.close()
        guard.release()
