"""Scheme B Frosted Obsidian Glass S19 Mechanics Toolbox Dialog.

Three integrated tools in one sleek window:
1. Smeech (史密奇) 9 Non-Unique Trait Dynamic Unlock Calculator
2. Sona (琴女) Collab Pool Reverse-Lookup & Viability Advisor (40 official groups)
3. Complete S19 Unlockable Champions Reference (32 champions with live 19.2 stats)
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QGridLayout, QHBoxLayout, QScrollArea, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)
from .localized import QDialog, QLabel, QLineEdit, QPushButton
from ..tw_text import ui_text

from ..s19_mechanics import (
    SMEECH_ID,
    SONA_ID,
    build_smeech_meta_presets,
    evaluate_collab_group,
    list_unlockable_champions,
    load_s19_mechanics,
    match_collab_groups,
    solve_smeech_unlock,
)
from ..team_planner import encode_team_code
from .theme import (
    BG_HEX,
    COST_COLORS,
    FG_HEX,
    FG_SOFT_HEX,
    GOLD_BRIGHT_HEX,
    GOLD_HEX,
    MUTED_HEX,
    SUCCESS_BG,
    SUCCESS_HEX,
    SURFACE_HEX,
    WARN_BG,
    WARN_HEX,
    app_icon,
    apply_dark_titlebar,
    brand_pixmap,
    qfont,
)
from .widgets import (
    ChampionPortrait,
    GlassCard,
    QtIconCache,
    SegmentedSwitch,
    pill_badge,
)

DANGER_HEX = "#F27474"


def cost_color(cost: int) -> str:
    return COST_COLORS.get(int(cost), "#8A92A3")


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            _clear_layout(item.layout())


class _UnitPickButton(QPushButton):
    """Compact portrait + name toggle tile for picking S19 champions."""

    def __init__(self, champ_meta: dict, icon_cache: QtIconCache, checked: bool = False, parent=None):
        super().__init__(parent)
        self.unit_id = champ_meta["id"]
        self.cost = int(champ_meta.get("cost") or 1)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(64, 64)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 2)
        lay.setSpacing(2)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        img = QLabel()
        img.setFixedSize(36, 36)
        img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        pix = icon_cache.get(self.unit_id, 36, radius=7)
        if pix:
            img.setPixmap(pix)
        else:
            img.setText(champ_meta.get("name", "")[:2])
        img.setStyleSheet(f"border: 1.5px solid {cost_color(self.cost)}; border-radius: 7px; background: #141720;")
        lay.addWidget(img, 0, Qt.AlignmentFlag.AlignCenter)

        name_lbl = QLabel(champ_meta.get("name", "")[:4])
        name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        name_lbl.setStyleSheet(f"color: {FG_HEX}; font-size: 10px; background: transparent; border: none;")
        lay.addWidget(name_lbl)

        self.setToolTip(f"{champ_meta.get('name', '')} ({self.cost}费)")
        self._apply_style()
        self.toggled.connect(lambda _: self._apply_style())

    def _apply_style(self):
        if self.isChecked():
            self.setStyleSheet(
                f"_UnitPickButton {{ background-color: rgba(229, 197, 122, 0.24); "
                f"border: 1.5px solid {GOLD_BRIGHT_HEX}; border-radius: 10px; }}"
            )
        else:
            self.setStyleSheet(
                "_UnitPickButton { background-color: rgba(24, 28, 40, 0.72); "
                "border: 1px solid rgba(154, 163, 184, 0.22); border-radius: 10px; }"
                "_UnitPickButton:hover { border-color: rgba(229, 197, 122, 0.65); "
                "background-color: rgba(34, 40, 56, 0.90); }"
            )


class QtS19ToolsDialog(QDialog):
    """Unified Frosted Obsidian Glass toolbox for S19 Smeech, Sona Collab, and all 32 Unlockables."""

    def __init__(
        self,
        catalog,
        *,
        get_live_board=None,
        get_collab_state=None,
        on_set_collab_highlight=None,
        on_copy_code=None,
        get_target_comp=None,
        on_lock_comp=None,
        initial_tab: str = "smeech",
        parent=None,
    ):
        super().__init__(parent)
        self.catalog = catalog
        self.pack = getattr(catalog, "pack", None) if catalog else None
        self.mechanics = load_s19_mechanics()
        self.icon_cache = QtIconCache()
        self.icon_cache.sync(catalog)
        self.get_live_board = get_live_board
        self.get_collab_state = get_collab_state
        self.on_set_collab_highlight = on_set_collab_highlight
        self.on_copy_code = on_copy_code
        self.get_target_comp = get_target_comp
        self.on_lock_comp = on_lock_comp
        self._artifact_mode: str = "artifacts"
        self._artifact_role_filter: str = "all"
        self._selected_artifact_id: str | None = None
        self._selected_radiant_id: str | None = None
        self._selected_craftable_id: str | None = None
        self._artifact_stats_cache: dict | None = None
        self._radiant_stats_cache: dict | None = None
        self._craftable_stats_cache: dict | None = None
        self._emblem_stats_cache: dict | None = None
        self._emblem_filter: str = "all"
        self._selected_emblem_id: str | None = None

        # Smeech calculator state
        self.smeech_board: list[str] = []
        self.smeech_level: int = 9
        self.smeech_emblems: dict[str, int] = {}
        self.smeech_collab_units: list[str] = []
        self._smeech_pick_buttons: dict[str, _UnitPickButton] = {}
        self._smeech_presets = build_smeech_meta_presets(self.pack, self.mechanics)

        # Collab advisor state
        self.collab_selected: list[str] = []
        self.active_collab_group_id: int | None = None
        self.collab_highlight_on: bool = False
        self._collab_pick_buttons: dict[str, _UnitPickButton] = {}
        if self.get_collab_state:
            st = self.get_collab_state() or {}
            self.smeech_collab_units = list(st.get("units") or [])
            self.collab_highlight_on = bool(st.get("highlight"))
            if st.get("group_id"):
                self.active_collab_group_id = int(st["group_id"])

        # Unlockables filter state
        self._unlock_cost_filter: int | None = None

        self.setObjectName("S19ToolsDialog")
        self.setWindowTitle("S19 赛季机制与数据工具箱 · 史密奇 / 琴女 / 解锁表 / 神器装备榜 / 纹章转阵")
        self.setWindowIcon(app_icon())
        self.resize(1100, 750)
        self.setMinimumSize(960, 640)
        self.setStyleSheet(f"QDialog#S19ToolsDialog {{ background-color: {BG_HEX}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top Bar
        header = QFrame()
        header.setObjectName("S19Header")
        header.setStyleSheet(
            f"QFrame#S19Header {{ background-color: {SURFACE_HEX}; "
            "border-bottom: 1px solid rgba(229, 197, 122, 0.24); }"
        )
        hl = QHBoxLayout(header)
        hl.setContentsMargins(18, 10, 18, 10)
        hl.setSpacing(12)

        logo_pix = brand_pixmap(22)
        if logo_pix:
            logo_ic = QLabel()
            logo_ic.setPixmap(logo_pix)
            logo_ic.setFixedSize(22, 22)
            hl.addWidget(logo_ic)

        title = QLabel("S19 赛季机制工具箱" if logo_pix else "◆  S19 赛季机制工具箱")
        title.setFont(qfont(13, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hl.addWidget(title)

        self.tab_switch = SegmentedSwitch(
            {
                "smeech": "史密奇 9 羁绊",
                "collab": "琴女合奏",
                "unlocks": "32 解锁表",
                "artifacts": "神器/装备榜",
                "emblems": "纹章转阵",
            },
            initial=initial_tab if initial_tab in ("smeech", "collab", "unlocks", "artifacts", "emblems") else "smeech",
        )
        self.tab_switch.changed.connect(self._switch_tab)
        hl.addWidget(self.tab_switch)
        hl.addStretch(1)

        close_btn = QPushButton("关闭")
        close_btn.setProperty("variant", "ghost")
        close_btn.clicked.connect(self.close)
        hl.addWidget(close_btn)
        root.addWidget(header)

        # Stacked pages
        self.stack = QStackedWidget()
        self.smeech_page = self._build_smeech_page()
        self.collab_page = self._build_collab_page()
        self.unlocks_page = self._build_unlocks_page()
        self.artifacts_page = self._build_artifacts_page()
        self.emblems_page = self._build_emblems_page()
        self.stack.addWidget(self.smeech_page)
        self.stack.addWidget(self.collab_page)
        self.stack.addWidget(self.unlocks_page)
        self.stack.addWidget(self.artifacts_page)
        self.stack.addWidget(self.emblems_page)
        root.addWidget(self.stack, 1)

        apply_dark_titlebar(self)

        # Initialize with live board if available, else top MetaTFT Smeech comp
        self._init_smeech_default()
        self._refresh_collab_view()
        self._refresh_unlocks_view()
        self._refresh_artifacts_view()
        self._refresh_emblems_view()
        self._switch_tab(self.tab_switch.value())

    def _switch_tab(self, key: str):
        mapping = {"smeech": 0, "collab": 1, "unlocks": 2, "artifacts": 3, "emblems": 4}
        self.stack.setCurrentIndex(mapping.get(key, 0))
        if key == "artifacts":
            self._refresh_artifacts_view()
        elif key == "emblems":
            self._refresh_emblems_view()

    def _copy_code(self, code: str, label: str, btn: QPushButton | None = None):
        if not code:
            return
        if self.on_copy_code:
            self.on_copy_code(code, label)
        else:
            QApplication.clipboard().setText(code)
        if btn is not None:
            orig = btn.text()
            btn.setText("✓ 已复制")
            QTimer.singleShot(1400, lambda b=btn, t=orig: b.setText(t) if b and not b.isHidden() else None)

    def _champion_portrait_dict(self, uid: str) -> dict:
        c = (self.mechanics.get("champions") or {}).get(uid) or {}
        return {
            "id": uid,
            "name": c.get("name", uid),
            "cost": int(c.get("cost") or 1),
        }

    # =====================================================================
    # TAB 1: SMEECH 9 NON-UNIQUE TRAIT CALCULATOR
    # =====================================================================

    def _build_smeech_page(self) -> QWidget:
        page = QWidget()
        outer = QHBoxLayout(page)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(14)

        # LEFT: Board Controls + Presets + Emblem + Champion Picker
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(10)

        # Action toolbar
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.sync_live_btn = QPushButton("读取当前盘面")
        self.sync_live_btn.setProperty("variant", "primary")
        self.sync_live_btn.setToolTip("自动导入最近一次 2D 识别到的场上英雄与等级")
        self.sync_live_btn.clicked.connect(self.load_from_live_board)
        bar.addWidget(self.sync_live_btn)

        lvl_lbl = QLabel("等级")
        lvl_lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 12px;")
        bar.addWidget(lvl_lbl)

        self.level_combo = QComboBox()
        self.level_combo.setFixedWidth(74)
        for lv in (7, 8, 9, 10):
            self.level_combo.addItem(ui_text(f"{lv} 级"), lv)
        self.level_combo.setCurrentIndex(2)  # 9 级
        self.level_combo.currentIndexChanged.connect(self._on_level_changed)
        bar.addWidget(self.level_combo)

        clear_btn = QPushButton("清空")
        clear_btn.setProperty("variant", "ghost")
        clear_btn.clicked.connect(self._clear_smeech_board)
        bar.addWidget(clear_btn)
        bar.addStretch(1)
        ll.addLayout(bar)

        # Live MetaTFT Smeech comp presets
        if self._smeech_presets:
            preset_lbl = QLabel("主流史密奇阵容一键导入（已去除史密奇，算 9 级解锁公式）")
            preset_lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            ll.addWidget(preset_lbl)

            pgrid = QGridLayout()
            pgrid.setSpacing(6)
            for idx, p in enumerate(self._smeech_presets[:6]):
                btn = QPushButton(f"{p['name']} · {p['avg']:.2f}")
                btn.setProperty("variant", "ghost")
                btn.setToolTip(f"前四 {p['top4']:.1f}% · 样本 {p['count']:,}\n{p['best_unlock_tip']}")
                btn.clicked.connect(lambda _=False, pr=p: self._apply_smeech_preset(pr))
                pgrid.addWidget(btn, idx // 3, idx % 3)
            ll.addLayout(pgrid)

        # Emblem row
        emb_row = QHBoxLayout()
        emb_row.setSpacing(6)
        emb_lbl = QLabel("转职纹章")
        emb_lbl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
        emb_row.addWidget(emb_lbl)

        self.emblem_combo = QComboBox()
        self.emblem_combo.setMinimumWidth(140)
        nu_traits = [
            t for t in (self.mechanics.get("traits") or {}).values()
            if t.get("counts_for_smeech")
        ]
        nu_traits.sort(key=lambda t: t["name"])
        for t in nu_traits:
            self.emblem_combo.addItem(ui_text(t["name"]), t["id"])
        emb_row.addWidget(self.emblem_combo)

        add_emb_btn = QPushButton("+ 纹章")
        add_emb_btn.setProperty("variant", "gold")
        add_emb_btn.clicked.connect(self._add_emblem)
        emb_row.addWidget(add_emb_btn)

        clr_emb_btn = QPushButton("清纹章")
        clr_emb_btn.setProperty("variant", "ghost")
        clr_emb_btn.clicked.connect(self._clear_emblems)
        emb_row.addWidget(clr_emb_btn)
        emb_row.addStretch(1)
        ll.addLayout(emb_row)

        self.emblem_tags_label = QLabel("")
        self.emblem_tags_label.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px;")
        self.emblem_tags_label.hide()
        ll.addWidget(self.emblem_tags_label)

        # Champion search & picker grid
        self.smeech_search = QLineEdit()
        self.smeech_search.setPlaceholderText("搜索英雄名或羁绊快速点选上场（例如：锤石 / 护卫 / 梅尔）")
        self.smeech_search.textChanged.connect(self._filter_smeech_picker)
        ll.addWidget(self.smeech_search)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        picker_host = QWidget()
        picker_host.setObjectName("SmeechPickerHost")
        picker_host.setStyleSheet("QWidget#SmeechPickerHost { background: transparent; }")
        self.smeech_picker_layout = QVBoxLayout(picker_host)
        self.smeech_picker_layout.setContentsMargins(2, 2, 6, 8)
        self.smeech_picker_layout.setSpacing(8)
        self._populate_smeech_picker()
        scroll.setWidget(picker_host)
        ll.addWidget(scroll, 1)

        outer.addWidget(left, 5)

        # RIGHT: Live Evaluation + Minimal Swap Solutions
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_host = QWidget()
        right_host.setObjectName("SmeechResultHost")
        right_host.setStyleSheet("QWidget#SmeechResultHost { background: transparent; }")
        self.smeech_result_layout = QVBoxLayout(right_host)
        self.smeech_result_layout.setContentsMargins(4, 0, 6, 10)
        self.smeech_result_layout.setSpacing(10)
        right_scroll.setWidget(right_host)

        outer.addWidget(right_scroll, 6)
        return page

    def _populate_smeech_picker(self):
        champs = self.mechanics.get("champions") or {}
        traits = self.mechanics.get("traits") or {}
        by_cost: dict[int, list[dict]] = {}
        for c in champs.values():
            if c["id"] == SMEECH_ID:
                continue
            by_cost.setdefault(int(c["cost"]), []).append(c)

        self._smeech_pick_buttons.clear()
        self._smeech_cost_groups = []
        for cost in sorted(by_cost.keys()):
            grp = QWidget()
            gl = QVBoxLayout(grp)
            gl.setContentsMargins(0, 0, 0, 0)
            gl.setSpacing(4)
            hdr = QLabel(f"{cost} 费弈子")
            hdr.setStyleSheet(f"color: {cost_color(cost)}; font-size: 11px; font-weight: 700;")
            gl.addWidget(hdr)

            grid = QGridLayout()
            grid.setSpacing(5)
            items = sorted(by_cost[cost], key=lambda x: x["name"])
            for idx, c in enumerate(items):
                btn = _UnitPickButton(c, self.icon_cache, checked=(c["id"] in self.smeech_board))
                t_names = " / ".join(traits[t]["name"] for t in c.get("traits", []) if t in traits)
                btn.setToolTip(f"{c['name']} ({cost}费)\n羁绊：{t_names}")
                btn.toggled.connect(lambda checked, uid=c["id"]: self._toggle_smeech_unit(uid, checked))
                self._smeech_pick_buttons[c["id"]] = btn
                grid.addWidget(btn, idx // 6, idx % 6)
            gl.addLayout(grid)
            self.smeech_picker_layout.addWidget(grp)
            self._smeech_cost_groups.append((grp, items))
        self.smeech_picker_layout.addStretch(1)

    def _filter_smeech_picker(self, text: str):
        q = (text or "").strip().lower()
        traits = self.mechanics.get("traits") or {}
        for grp, items in self._smeech_cost_groups:
            any_vis = False
            for c in items:
                t_names = " ".join(traits[t]["name"] for t in c.get("traits", []) if t in traits)
                hay = f"{c['name']} {c.get('en_name', '')} {t_names}".lower()
                vis = (not q) or (q in hay)
                btn = self._smeech_pick_buttons.get(c["id"])
                if btn:
                    btn.setVisible(vis)
                if vis:
                    any_vis = True
            grp.setVisible(any_vis)

    def _sync_smeech_buttons(self):
        board_set = set(self.smeech_board)
        for uid, btn in self._smeech_pick_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(uid in board_set)
            btn._apply_style()
            btn.blockSignals(False)

    def _toggle_smeech_unit(self, uid: str, checked: bool):
        if checked and uid not in self.smeech_board:
            self.smeech_board.append(uid)
        elif not checked and uid in self.smeech_board:
            self.smeech_board.remove(uid)
        self._refresh_smeech_result()

    def _on_level_changed(self):
        self.smeech_level = int(self.level_combo.currentData() or 9)
        self._refresh_smeech_result()

    def _add_emblem(self):
        tid = self.emblem_combo.currentData()
        if not tid:
            return
        self.smeech_emblems[tid] = self.smeech_emblems.get(tid, 0) + 1
        self._refresh_emblem_tags()
        self._refresh_smeech_result()

    def _clear_emblems(self):
        self.smeech_emblems.clear()
        self._refresh_emblem_tags()
        self._refresh_smeech_result()

    def _refresh_emblem_tags(self):
        traits = self.mechanics.get("traits") or {}
        if not self.smeech_emblems:
            self.emblem_tags_label.hide()
            return
        parts = [f"{traits[tid]['name']}+{cnt}" for tid, cnt in self.smeech_emblems.items() if tid in traits]
        self.emblem_tags_label.setText("已加转职纹章：" + "  ·  ".join(parts))
        self.emblem_tags_label.show()

    def _clear_smeech_board(self):
        self.smeech_board = []
        self._sync_smeech_buttons()
        self._refresh_smeech_result()

    def _apply_smeech_preset(self, preset: dict):
        self.smeech_board = list(preset.get("units_without_smeech") or [])
        self.level_combo.setCurrentIndex(2)  # 9 级
        self.smeech_level = 9
        self._sync_smeech_buttons()
        self._refresh_smeech_result()

    def load_from_live_board(self):
        if not self.get_live_board:
            return
        live = self.get_live_board() or {}
        units = [u for u in (live.get("units") or []) if u in (self.mechanics.get("champions") or {}) and u != SMEECH_ID]
        if units:
            self.smeech_board = list(dict.fromkeys(units))
        lv = live.get("level")
        if isinstance(lv, int) and 7 <= lv <= 10:
            self.smeech_level = lv
            idx = self.level_combo.findData(lv)
            if idx >= 0:
                self.level_combo.setCurrentIndex(idx)
        self._sync_smeech_buttons()
        self._refresh_smeech_result()

    def _init_smeech_default(self):
        if self.get_live_board:
            live = self.get_live_board() or {}
            units = [u for u in (live.get("units") or []) if u in (self.mechanics.get("champions") or {}) and u != SMEECH_ID]
            if units:
                self.load_from_live_board()
                return
        if self._smeech_presets:
            self._apply_smeech_preset(self._smeech_presets[0])
        else:
            self._refresh_smeech_result()

    def _refresh_smeech_result(self):
        _clear_layout(self.smeech_result_layout)
        res = solve_smeech_unlock(
            self.smeech_board,
            level=self.smeech_level,
            emblems=self.smeech_emblems,
            collab_units=self.smeech_collab_units,
            max_solutions=4,
            mechanics=self.mechanics,
        )
        base = res["base"]
        cnt = base["smeech_count"]
        ready = base["smeech_ready"]

        # 1. Status Summary Card
        summary_card = GlassCard(radius=12, clickable=False)
        sl = QVBoxLayout(summary_card)
        sl.setContentsMargins(14, 12, 14, 12)
        sl.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        count_lbl = QLabel(f"{cnt} / 9")
        count_lbl.setFont(qfont(22, True))
        count_lbl.setStyleSheet(f"color: {SUCCESS_HEX if ready else GOLD_BRIGHT_HEX};")
        top_row.addWidget(count_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        hdr = QLabel("有效非单人羁绊（史密奇解锁条件：9 级 + 9 非单人羁绊）")
        hdr.setWordWrap(True)
        hdr.setFont(qfont(10, True))
        hdr.setStyleSheet(f"color: {FG_HEX};")
        title_col.addWidget(hdr)

        sub = QLabel(res["note"])
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color: {SUCCESS_HEX if ready else FG_SOFT_HEX}; font-size: 11px;")
        title_col.addWidget(sub)
        top_row.addLayout(title_col, 1)
        sl.addLayout(top_row)

        # Current board portraits
        if base["units"]:
            crow = QHBoxLayout()
            crow.setSpacing(4)
            clbl = QLabel(f"当前 ({len(base['units'])}人)：")
            clbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            crow.addWidget(clbl)
            for uid in base["units"][:10]:
                crow.addWidget(ChampionPortrait(self._champion_portrait_dict(uid), self.icon_cache, size=28, show_name=False))
            crow.addStretch(1)
            sl.addLayout(crow)

        # Active non-unique badges
        if base["non_unique_active"]:
            albl = QLabel("✓ 已计入非单人羁绊：" + "  ·  ".join(f"{t['name']}({t['count']})" for t in base["non_unique_active"]))
            albl.setWordWrap(True)
            albl.setStyleSheet(
                f"color: {GOLD_BRIGHT_HEX}; background: rgba(229, 197, 122, 0.12); "
                "border: 1px solid rgba(229, 197, 122, 0.28); border-radius: 8px; padding: 5px 8px; font-size: 11px;"
            )
            sl.addWidget(albl)

        # Pending (1 away) badges
        if base["non_unique_pending"]:
            plbl = QLabel("⚡ 差 1 张即亮：" + "  ·  ".join(f"{t['name']}({t['count']}/{t['min_units']})" for t in base["non_unique_pending"][:8]))
            plbl.setWordWrap(True)
            plbl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
            sl.addWidget(plbl)

        # Unique (does NOT count) warning
        if base["unique_active"]:
            ulbl = QLabel(
                "⚠ 单人专属羁绊（不计入 9 羁绊，防踩坑）："
                + "、".join(t["name"] for t in base["unique_active"])
            )
            ulbl.setWordWrap(True)
            ulbl.setStyleSheet(
                f"color: {WARN_HEX}; background: {WARN_BG}; "
                "border: 1px solid rgba(245, 194, 107, 0.30); border-radius: 8px; padding: 5px 8px; font-size: 11px;"
            )
            sl.addWidget(ulbl)

        if self.smeech_collab_units:
            cinfo = QLabel(f"♪ 已联动本局合奏池（{len(self.smeech_collab_units)} 张），凑满 3 合奏会自动计入 1 个非单人羁绊。")
            cinfo.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            sl.addWidget(cinfo)

        self.smeech_result_layout.addWidget(summary_card)

        # 2. Recommended Unlock Solutions
        sol_hdr = QLabel("最优解锁补牌公式（9 级凑满 9 非单人 → 下回合刷出史密奇后立刻卖掉打工卡）")
        sol_hdr.setWordWrap(True)
        sol_hdr.setFont(qfont(10, True))
        sol_hdr.setStyleSheet(f"color: {GOLD_HEX}; margin-top: 2px;")
        self.smeech_result_layout.addWidget(sol_hdr)

        if ready:
            done_card = GlassCard(radius=11, clickable=False)
            dl = QVBoxLayout(done_card)
            dl.setContentsMargins(14, 12, 14, 12)
            dl.addWidget(QLabel("✓ 无需额外换牌！保持当前羁绊到 9 级，下一波商店必刷 7 费史密奇。"))
            self.smeech_result_layout.addWidget(done_card)
        elif not res["solutions"]:
            empty_card = GlassCard(radius=11, clickable=False)
            el = QVBoxLayout(empty_card)
            el.setContentsMargins(14, 12, 14, 12)
            msg = QLabel(
                "请先在左侧点选你当前场上的 4~8 张英雄（或点击顶部「读取当前盘面」/ 一键导入主流阵容），"
                "系统会毫秒级算出最少花几块钱补哪几张低费卡即可凑满 9 非单人羁绊。"
            )
            msg.setWordWrap(True)
            msg.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 12px;")
            el.addWidget(msg)
            self.smeech_result_layout.addWidget(empty_card)
        else:
            for idx, sol in enumerate(res["solutions"], 1):
                card = GlassCard(radius=11, clickable=False)
                cl = QVBoxLayout(card)
                cl.setContentsMargins(12, 10, 12, 10)
                cl.setSpacing(6)

                head = QHBoxLayout()
                head.setSpacing(6)
                swap_cnt = sol["swap_count"]
                tag = f"方案 {idx} · {'零换牌补位' if swap_cnt == 0 else f'临下 {swap_cnt} 张'}"
                head.addWidget(pill_badge(tag, color=GOLD_BRIGHT_HEX))
                head.addWidget(pill_badge(f"约 {sol['gold_cost']} 金", color=SUCCESS_HEX, bg=SUCCESS_BG, border="rgba(72, 199, 142, 0.36)"))
                head.addWidget(pill_badge(f"凑齐 {sol['total_non_unique']}/9", color=FG_HEX, bg="rgba(255,255,255,0.08)", border="rgba(255,255,255,0.18)"))
                head.addStretch(1)

                trial_units = [u for u in base["units"] if u not in sol["drop_units"]] + list(sol["add_units"])
                code = encode_team_code(trial_units, 19)
                if code:
                    cbtn = QPushButton("复制解锁码")
                    cbtn.setProperty("variant", "mini")
                    cbtn.clicked.connect(lambda _=False, cd=code, b=cbtn, i=idx: self._copy_code(cd, f"史密奇解锁方案{i}", b))
                    head.addWidget(cbtn)
                cl.addLayout(head)

                # Visual swap strip
                strip = QHBoxLayout()
                strip.setSpacing(6)
                if sol["drop_units"]:
                    dlbl = QLabel("临时下：")
                    dlbl.setStyleSheet(f"color: {DANGER_HEX}; font-size: 11px; font-weight: 700;")
                    strip.addWidget(dlbl)
                    for uid in sol["drop_units"]:
                        strip.addWidget(ChampionPortrait(self._champion_portrait_dict(uid), self.icon_cache, size=34, dim=True, show_name=True))
                    arr = QLabel("→")
                    arr.setFont(qfont(13, True))
                    arr.setStyleSheet(f"color: {GOLD_HEX};")
                    strip.addWidget(arr)

                albl = QLabel("临时上：")
                albl.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11px; font-weight: 700;")
                strip.addWidget(albl)
                for uid in sol["add_units"]:
                    strip.addWidget(ChampionPortrait(self._champion_portrait_dict(uid), self.icon_cache, size=36, show_name=True))
                strip.addStretch(1)
                cl.addLayout(strip)

                nt = QLabel("新补亮羁绊：" + "、".join(sol["new_traits"]))
                nt.setWordWrap(True)
                nt.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
                cl.addWidget(nt)

                self.smeech_result_layout.addWidget(card)

        self.smeech_result_layout.addStretch(1)

    # =====================================================================
    # TAB 2: SONA COLLAB ADAPTER & 40-GROUP REVERSE LOOKUP
    # =====================================================================

    def _build_collab_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 12, 16, 14)
        root.setSpacing(10)

        # Top "Where to find Collab in-game" guide banner
        guide = GlassCard(radius=11, clickable=False)
        gl = QHBoxLayout(guide)
        gl.setContentsMargins(12, 8, 12, 8)
        gl.setSpacing(10)
        g_badge = pill_badge("开局 3 秒看合奏", color=GOLD_BRIGHT_HEX)
        gl.addWidget(g_badge)
        g_txt = QLabel(
            "游戏里没有单独的「本局合奏」按钮 → ① 点右上角【小队规划器】按羁绊筛选「合奏」可看全套；"
            "② 更快的办法：1-2 / 2-1 商店里随便看到 1~2 张带【合奏】图标的英雄，在左侧点一下头像，"
            "系统直接从官方 40 组预设池里秒推本局全部 5~6 张合奏卡！"
        )
        g_txt.setWordWrap(True)
        g_txt.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
        gl.addWidget(g_txt, 1)
        root.addWidget(guide)

        body = QHBoxLayout()
        body.setSpacing(14)

        # LEFT: Reverse-lookup Champion Picker + Matched Candidate Groups
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)

        lbar = QHBoxLayout()
        lbar.setSpacing(6)
        self.collab_search = QLineEdit()
        self.collab_search.setPlaceholderText("搜索你在商店看到的合奏英雄（点 1~2 张即定位本局合奏池）")
        self.collab_search.textChanged.connect(self._filter_collab_picker)
        lbar.addWidget(self.collab_search, 1)

        cclr = QPushButton("重置")
        cclr.setProperty("variant", "ghost")
        cclr.clicked.connect(self._clear_collab_selection)
        lbar.addWidget(cclr)
        ll.addLayout(lbar)

        self.collab_match_hint = QLabel("")
        self.collab_match_hint.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
        ll.addWidget(self.collab_match_hint)

        # Candidate preset pills area
        cand_scroll = QScrollArea()
        cand_scroll.setWidgetResizable(True)
        cand_scroll.setFixedHeight(104)
        cand_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cand_host = QWidget()
        cand_host.setObjectName("CollabCandHost")
        cand_host.setStyleSheet("QWidget#CollabCandHost { background: transparent; }")
        self.collab_cand_layout = QVBoxLayout(cand_host)
        self.collab_cand_layout.setContentsMargins(0, 0, 4, 0)
        self.collab_cand_layout.setSpacing(4)
        cand_scroll.setWidget(cand_host)
        ll.addWidget(cand_scroll)

        # Picker of champions that appear in the 40 preset Collab groups
        cp_scroll = QScrollArea()
        cp_scroll.setWidgetResizable(True)
        cp_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cp_host = QWidget()
        cp_host.setObjectName("CollabPickerHost")
        cp_host.setStyleSheet("QWidget#CollabPickerHost { background: transparent; }")
        self.collab_picker_layout = QVBoxLayout(cp_host)
        self.collab_picker_layout.setContentsMargins(2, 2, 6, 8)
        self.collab_picker_layout.setSpacing(8)
        self._populate_collab_picker()
        cp_scroll.setWidget(cp_host)
        ll.addWidget(cp_scroll, 1)

        body.addWidget(left, 5)

        # RIGHT: Selected Collab Pool Report
        r_scroll = QScrollArea()
        r_scroll.setWidgetResizable(True)
        r_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        r_scroll.setFrameShape(QFrame.Shape.NoFrame)
        r_host = QWidget()
        r_host.setObjectName("CollabReportHost")
        r_host.setStyleSheet("QWidget#CollabReportHost { background: transparent; }")
        self.collab_report_layout = QVBoxLayout(r_host)
        self.collab_report_layout.setContentsMargins(4, 0, 6, 10)
        self.collab_report_layout.setSpacing(10)
        r_scroll.setWidget(r_host)

        body.addWidget(r_scroll, 6)
        root.addLayout(body, 1)
        return page

    def _populate_collab_picker(self):
        champs = self.mechanics.get("champions") or {}
        possible_ids: set[str] = set()
        for g in self.mechanics.get("collab_groups") or []:
            possible_ids.update(g.get("units") or [])

        by_cost: dict[int, list[dict]] = {}
        for uid in possible_ids:
            if uid in champs:
                by_cost.setdefault(int(champs[uid]["cost"]), []).append(champs[uid])

        self._collab_pick_buttons.clear()
        self._collab_cost_groups = []
        for cost in sorted(by_cost.keys()):
            grp = QWidget()
            gl = QVBoxLayout(grp)
            gl.setContentsMargins(0, 0, 0, 0)
            gl.setSpacing(4)
            hdr = QLabel(f"{cost} 费可选合奏弈子")
            hdr.setStyleSheet(f"color: {cost_color(cost)}; font-size: 11px; font-weight: 700;")
            gl.addWidget(hdr)

            grid = QGridLayout()
            grid.setSpacing(5)
            items = sorted(by_cost[cost], key=lambda x: x["name"])
            for idx, c in enumerate(items):
                btn = _UnitPickButton(c, self.icon_cache, checked=(c["id"] in self.collab_selected))
                btn.toggled.connect(lambda checked, uid=c["id"]: self._toggle_collab_unit(uid, checked))
                self._collab_pick_buttons[c["id"]] = btn
                grid.addWidget(btn, idx // 6, idx % 6)
            gl.addLayout(grid)
            self.collab_picker_layout.addWidget(grp)
            self._collab_cost_groups.append((grp, items))
        self.collab_picker_layout.addStretch(1)

    def _filter_collab_picker(self, text: str):
        q = (text or "").strip().lower()
        for grp, items in self._collab_cost_groups:
            any_vis = False
            for c in items:
                hay = f"{c['name']} {c.get('en_name', '')}".lower()
                vis = (not q) or (q in hay)
                btn = self._collab_pick_buttons.get(c["id"])
                if btn:
                    btn.setVisible(vis)
                if vis:
                    any_vis = True
            grp.setVisible(any_vis)

    def _toggle_collab_unit(self, uid: str, checked: bool):
        if checked and uid not in self.collab_selected:
            self.collab_selected.append(uid)
        elif not checked and uid in self.collab_selected:
            self.collab_selected.remove(uid)
        self.active_collab_group_id = None
        self._refresh_collab_view()

    def _clear_collab_selection(self):
        self.collab_selected = []
        self.active_collab_group_id = None
        for btn in self._collab_pick_buttons.values():
            btn.blockSignals(True)
            btn.setChecked(False)
            btn._apply_style()
            btn.blockSignals(False)
        self._refresh_collab_view()

    def _select_collab_group(self, gid: int):
        self.active_collab_group_id = gid
        self._refresh_collab_view()

    def _toggle_collab_shop_highlight(self, units: list[str], group_id: int | None):
        self.collab_highlight_on = not self.collab_highlight_on
        self.smeech_collab_units = list(units) if self.collab_highlight_on else []
        if self.on_set_collab_highlight:
            self.on_set_collab_highlight(list(units), self.collab_highlight_on, group_id)
        self._refresh_collab_view()
        self._refresh_smeech_result()

    def _sync_collab_to_smeech(self, units: list[str]):
        self.smeech_collab_units = list(units)
        self._refresh_smeech_result()
        self.tab_switch.set_value("smeech", emit=True)

    def _refresh_collab_view(self):
        champs = self.mechanics.get("champions") or {}
        matches = match_collab_groups(self.collab_selected, self.mechanics)

        if not self.collab_selected:
            self.collab_match_hint.setText("共 40 组官方合奏池 · 点选任意 1~2 张商店看到的合奏卡即可秒定位")
        elif len(matches) == 1:
            self.collab_match_hint.setText(f"✓ 已唯一锁定：第 #{matches[0]['id']} 号合奏池！")
        elif len(matches) > 1:
            self.collab_match_hint.setText(f"已缩小至 {len(matches)} 个候选合奏池（再点 1 张卡或直接点击下方候选池）")
        else:
            self.collab_match_hint.setText("未匹配到标准预设池 · 已按你自选的合奏弈子直接生成适配报告")

        # Update candidate buttons list
        _clear_layout(self.collab_cand_layout)
        chosen_group = None
        if matches:
            if self.active_collab_group_id is not None:
                chosen_group = next((g for g in matches if g["id"] == self.active_collab_group_id), None)
            if chosen_group is None:
                chosen_group = matches[0]
                self.active_collab_group_id = chosen_group["id"]

            for g in matches[:8]:
                names = " · ".join(champs[u]["name"] for u in g["units"] if u in champs)
                is_cur = chosen_group and g["id"] == chosen_group["id"]
                btn = QPushButton(f"#{g['id']:02d}  {names}")
                btn.setProperty("variant", "gold" if is_cur else "ghost")
                btn.setStyleSheet("text-align: left; padding: 4px 10px;")
                btn.clicked.connect(lambda _=False, gid=g["id"]: self._select_collab_group(gid))
                self.collab_cand_layout.addWidget(btn)
        self.collab_cand_layout.addStretch(1)

        # Render right report
        _clear_layout(self.collab_report_layout)
        if chosen_group:
            report = evaluate_collab_group(
                chosen_group["units"], pack=self.pack, mechanics=self.mechanics, group_id=chosen_group["id"]
            )
        elif self.collab_selected:
            report = evaluate_collab_group(self.collab_selected, pack=self.pack, mechanics=self.mechanics)
        else:
            return

        grade = report["grade"]
        grade_fg = GOLD_BRIGHT_HEX if grade == "S" else (SUCCESS_HEX if grade == "A" else WARN_HEX)
        grade_bg = (
            "rgba(229, 197, 122, 0.22)" if grade == "S"
            else (SUCCESS_BG if grade == "A" else WARN_BG)
        )

        # 1. Verdict + Full Collab Pool Card
        head_card = GlassCard(radius=12, clickable=False)
        hl = QVBoxLayout(head_card)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(9)

        top = QHBoxLayout()
        top.setSpacing(10)
        g_lbl = QLabel(f"{grade} 级")
        g_lbl.setFont(qfont(18, True))
        g_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        g_lbl.setFixedSize(62, 46)
        g_lbl.setStyleSheet(
            f"color: {grade_fg}; background: {grade_bg}; "
            f"border: 1.5px solid {grade_fg}; border-radius: 10px;"
        )
        top.addWidget(g_lbl)

        vcol = QVBoxLayout()
        vcol.setSpacing(2)
        gid_txt = f"第 #{report['group_id']} 号合奏池" if report.get("group_id") else "自定义合奏池"
        vt = QLabel(f"{gid_txt}  ·  评分 {report['score']}")
        vt.setFont(qfont(11, True))
        vt.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        vcol.addWidget(vt)

        vd = QLabel(report["verdict"])
        vd.setWordWrap(True)
        vd.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; font-weight: 700;")
        vcol.addWidget(vd)
        top.addLayout(vcol, 1)
        hl.addLayout(top)

        # Full pool portraits + Sona
        prow = QHBoxLayout()
        prow.setSpacing(6)
        for uid in report["units"]:
            prow.addWidget(ChampionPortrait(self._champion_portrait_dict(uid), self.icon_cache, size=42, show_name=True))
        plus = QLabel("+")
        plus.setFont(qfont(13, True))
        plus.setStyleSheet(f"color: {GOLD_HEX};")
        prow.addWidget(plus)
        prow.addWidget(ChampionPortrait(self._champion_portrait_dict(SONA_ID), self.icon_cache, size=42, is_star=True, show_name=True))
        prow.addStretch(1)
        hl.addLayout(prow)

        # Action buttons
        abtn_row = QHBoxLayout()
        abtn_row.setSpacing(6)
        hl_btn = QPushButton("✓ 商店已高亮合奏牌" if self.collab_highlight_on else "高亮商店合奏牌")
        hl_btn.setProperty("variant", "primary" if self.collab_highlight_on else "gold")
        hl_btn.setToolTip("开启后，商店刷到本局这 5~6 张合奏卡时会亮起金色穿透高亮框")
        hl_btn.clicked.connect(
            lambda _=False, us=list(report["units"]), gid=report.get("group_id"): self._toggle_collab_shop_highlight(us, gid)
        )
        abtn_row.addWidget(hl_btn)

        sm_btn = QPushButton("联动史密奇计算")
        sm_btn.setProperty("variant", "ghost")
        sm_btn.clicked.connect(lambda _=False, us=list(report["units"]): self._sync_collab_to_smeech(us))
        abtn_row.addWidget(sm_btn)

        if report.get("team_code"):
            cp_btn = QPushButton("复制合奏阵容码")
            cp_btn.setProperty("variant", "ghost")
            cp_btn.clicked.connect(
                lambda _=False, cd=report["team_code"], b=cp_btn: self._copy_code(cd, gid_txt, b)
            )
            abtn_row.addWidget(cp_btn)
        abtn_row.addStretch(1)
        hl.addLayout(abtn_row)

        for reason in report["reasons"]:
            rl = QLabel(f"• {reason}")
            rl.setWordWrap(True)
            rl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
            hl.addWidget(rl)

        self.collab_report_layout.addWidget(head_card)

        # 2. Best 3-Collab Early Opener + Meta Transitions
        op_card = GlassCard(radius=11, clickable=False)
        ol = QVBoxLayout(op_card)
        ol.setContentsMargins(12, 10, 12, 10)
        ol.setSpacing(7)

        ol_hdr = QLabel("前期 3 合奏最优连胜过渡（早开 3 合奏叠满 20 次灵光一闪）")
        ol_hdr.setFont(qfont(10, True))
        ol_hdr.setStyleSheet(f"color: {GOLD_HEX};")
        ol.addWidget(ol_hdr)

        op_row = QHBoxLayout()
        op_row.setSpacing(8)
        for uid in report["best_opener"]:
            op_row.addWidget(ChampionPortrait(self._champion_portrait_dict(uid), self.icon_cache, size=38, show_name=True))
        if report["internal_active"]:
            sy = QLabel("自带联动：" + " / ".join(t["name"] for t in report["internal_active"]))
            sy.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11px; font-weight: 700;")
            op_row.addWidget(sy)
        op_row.addStretch(1)
        ol.addLayout(op_row)

        if report["top_comps"]:
            mc_lbl = QLabel("契合 19.2 实时高胜率转阵方向（MetaTFT 真实统计）：")
            mc_lbl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px; font-weight: 700; margin-top: 2px;")
            ol.addWidget(mc_lbl)
            for c in report["top_comps"][:3]:
                line = QLabel(
                    f"  ▸ {c['name']}  ·  均名 {c['avg']:.2f} / 前四 {c['top4']:.1f}%  "
                    f"（重合 {c['overlap_count']} 卡：{'、'.join(c['overlap_names'])}）"
                )
                line.setWordWrap(True)
                line.setStyleSheet(f"color: {FG_HEX}; font-size: 11px;")
                ol.addWidget(line)

        self.collab_report_layout.addWidget(op_card)

        # 3. Level 10 Sona Band & Item Cheat Sheet
        sona_card = GlassCard(radius=11, clickable=False)
        snl = QVBoxLayout(sona_card)
        snl.setContentsMargins(12, 10, 12, 10)
        snl.setSpacing(6)

        sn_hdr = QLabel("10 级娑娜（琴女）上场速查 · 音乐总监选乐队 & 出装红黑榜")
        sn_hdr.setFont(qfont(10, True))
        sn_hdr.setStyleSheet(f"color: {GOLD_HEX};")
        snl.addWidget(sn_hdr)

        bb = report["best_band"]
        band_lbl = QLabel(f"♪ 推荐客串乐队：【{bb['name']}】 — {bb['note']}")
        band_lbl.setWordWrap(True)
        band_lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
        snl.addWidget(band_lbl)

        gear_good = QLabel("✓ 核心出装：蓝霸符（最优）> 适应性头盔  +  羊刀 / 法爆 / 帽子 / 大天使 / 红霸符（攻速与攻击力全部转化为法强！）")
        gear_good.setWordWrap(True)
        gear_good.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11px;")
        snl.addWidget(gear_good)

        gear_bad = QLabel("✕ 严禁踩坑：绝对不要给琴女做【朔极之矛（青龙刀）】——琴女无法普攻，无法触发青龙刀回蓝！")
        gear_bad.setWordWrap(True)
        gear_bad.setStyleSheet(f"color: {DANGER_HEX}; font-size: 11px;")
        snl.addWidget(gear_bad)

        self.collab_report_layout.addWidget(sona_card)
        self.collab_report_layout.addStretch(1)

    # =====================================================================
    # TAB 3: ALL 32 S19 UNLOCKABLE CHAMPIONS REFERENCE
    # =====================================================================

    def _build_unlocks_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 12, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.unlock_search = QLineEdit()
        self.unlock_search.setPlaceholderText("搜索英雄名 / 羁绊 / 解锁关键词（如：史密奇 / 霞 / 85 / 前两排 / 利息 / 凯尔）")
        self.unlock_search.textChanged.connect(lambda _: self._refresh_unlocks_view())
        top.addWidget(self.unlock_search, 1)

        self.unlock_cost_switch = SegmentedSwitch(
            {
                "all": "全部",
                "7": "7费",
                "5": "5费",
                "4": "4费",
                "3": "3费",
                "2": "2费",
                "1": "1费",
            },
            initial="all",
        )
        self.unlock_cost_switch.changed.connect(self._on_unlock_cost_changed)
        top.addWidget(self.unlock_cost_switch)
        root.addLayout(top)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        host.setObjectName("UnlocksHost")
        host.setStyleSheet("QWidget#UnlocksHost { background: transparent; }")
        self.unlocks_layout = QVBoxLayout(host)
        self.unlocks_layout.setContentsMargins(2, 2, 6, 8)
        self.unlocks_layout.setSpacing(7)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)
        return page

    def _on_unlock_cost_changed(self, key: str):
        self._unlock_cost_filter = None if key == "all" else int(key)
        self._refresh_unlocks_view()

    def _refresh_unlocks_view(self):
        _clear_layout(self.unlocks_layout)
        rows = list_unlockable_champions(
            self.mechanics,
            pack=self.pack,
            cost_filter=self._unlock_cost_filter,
            query=self.unlock_search.text(),
        )
        if not rows:
            empty = QLabel("没有匹配的解锁弈子，请清空搜索词重试。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 20px;")
            self.unlocks_layout.addWidget(empty)
            self.unlocks_layout.addStretch(1)
            return

        for r in rows:
            card = GlassCard(radius=10, clickable=False)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(12, 8, 12, 8)
            cl.setSpacing(10)

            cl.addWidget(ChampionPortrait(
                {"id": r["id"], "name": r["name"], "cost": r["cost"]},
                self.icon_cache, size=40, show_name=False,
            ))

            mid = QVBoxLayout()
            mid.setSpacing(3)
            name_row = QHBoxLayout()
            name_row.setSpacing(6)
            nl = QLabel(r["name"])
            nl.setFont(qfont(11, True))
            nl.setStyleSheet(f"color: {cost_color(r['cost'])};")
            name_row.addWidget(nl)
            name_row.addWidget(pill_badge(f"{r['cost']} 费", color=cost_color(r["cost"]), bg="rgba(255,255,255,0.06)", border="rgba(255,255,255,0.16)"))
            if r.get("level_required"):
                name_row.addWidget(pill_badge(f"需 {r['level_required']} 级", color=WARN_HEX, bg=WARN_BG, border="rgba(244, 184, 96, 0.36)"))
            if r.get("traits"):
                tl = QLabel(" / ".join(r["traits"]))
                tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
                name_row.addWidget(tl)
            name_row.addStretch(1)
            mid.addLayout(name_row)

            cond_lbl = QLabel(r["condition"])
            cond_lbl.setWordWrap(True)
            cond_lbl.setStyleSheet(f"color: {FG_HEX}; font-size: 12px;")
            mid.addWidget(cond_lbl)
            cl.addLayout(mid, 1)

            # Right live MetaTFT stats
            if r.get("avg") is not None:
                stat_col = QVBoxLayout()
                stat_col.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                stat_col.setSpacing(1)
                avg_lbl = QLabel(f"均名 {r['avg']:.2f}")
                avg_lbl.setFont(qfont(10, True))
                avg_lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if r['avg'] <= 3.5 else FG_SOFT_HEX};")
                stat_col.addWidget(avg_lbl)
                if r.get("pick") is not None:
                    pk_lbl = QLabel(f"出场 {r['pick']:.1f}%")
                    pk_lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                    stat_col.addWidget(pk_lbl)
                cl.addLayout(stat_col)

            self.unlocks_layout.addWidget(card)
        self.unlocks_layout.addStretch(1)

    # =========================================================================
    # TAB 4: S19 ORNN ARTIFACT TWO-WAY LOOKUP
    # =========================================================================
    def _build_artifacts_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        # Locked-comp Top Artifacts recommendation strip (auto-populated when target comp is locked)
        self.art_locked_card = GlassCard(radius=11, clickable=False, tone="gold")
        self.art_locked_layout = QVBoxLayout(self.art_locked_card)
        self.art_locked_layout.setContentsMargins(12, 8, 12, 9)
        self.art_locked_layout.setSpacing(6)
        self.art_locked_card.hide()
        root.addWidget(self.art_locked_card)

        # Category sub-switch (32 Artifacts / 36 Radiants / 36 Craftables) + Search + Role filter
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)
        self.art_mode_switch = SegmentedSwitch(
            {
                "artifacts": "奥恩神器 (32)",
                "radiants": "光明装双源榜 (36)",
                "craftables": "成装专家榜 (36)",
            },
            initial="artifacts",
        )
        self.art_mode_switch.changed.connect(self._set_artifact_mode)
        top_bar.addWidget(self.art_mode_switch)

        self.art_search = QLineEdit()
        self.art_search.setPlaceholderText("搜索装备名称 / 效果 / 适配英雄（如：枯萎、鱼骨头、水银、光明血手）…")
        self.art_search.textChanged.connect(lambda _: self._refresh_artifacts_list())
        top_bar.addWidget(self.art_search, 1)
        root.addLayout(top_bar)

        self.art_role_bar_widget = QWidget()
        rbar = QHBoxLayout(self.art_role_bar_widget)
        rbar.setContentsMargins(0, 0, 0, 0)
        rbar.setSpacing(8)
        self.art_role_switch = SegmentedSwitch(
            {
                "all": "全部",
                "commit": "定阵 T0",
                "strong": "顺手 T1",
                "specialist": "特化 T2*",
                "weak": "偏弱 T3",
                "carry_ap": "法系",
                "carry_ad": "物理/攻速",
                "carry_melee": "近战",
                "tank": "前排",
            },
            initial="all",
        )
        self.art_role_switch.changed.connect(self._set_artifact_role_filter)
        rbar.addWidget(self.art_role_switch)
        rbar.addStretch(1)
        root.addWidget(self.art_role_bar_widget)

        # Split pane: Left ranked list | Right detailed pairing card
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_inner = QWidget()
        left_inner.setStyleSheet("background: transparent;")
        self.art_list_layout = QVBoxLayout(left_inner)
        self.art_list_layout.setContentsMargins(0, 2, 6, 8)
        self.art_list_layout.setSpacing(6)
        left_scroll.setWidget(left_inner)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_inner = QWidget()
        right_inner.setStyleSheet("background: transparent;")
        self.art_detail_layout = QVBoxLayout(right_inner)
        self.art_detail_layout.setContentsMargins(6, 2, 4, 8)
        self.art_detail_layout.setSpacing(10)
        right_scroll.setWidget(right_inner)

        splitter.addWidget(left_scroll)
        splitter.addWidget(right_scroll)
        splitter.setSizes([470, 570])
        root.addWidget(splitter, 1)
        return page

    def _set_artifact_mode(self, mode_key: str):
        self._artifact_mode = mode_key
        if hasattr(self, "art_role_bar_widget"):
            self.art_role_bar_widget.setVisible(mode_key == "artifacts")
        self._refresh_artifacts_list()

    def _set_artifact_role_filter(self, role_key: str):
        self._artifact_role_filter = role_key
        self._refresh_artifacts_list()

    def _get_artifact_stats(self) -> dict:
        if self._artifact_stats_cache is None and self.catalog:
            from ..artifacts import artifact_stats_table
            self._artifact_stats_cache = artifact_stats_table(self.catalog)
        return self._artifact_stats_cache or {}

    def _get_radiant_stats(self) -> dict:
        if self._radiant_stats_cache is None and self.catalog:
            from ..item_intelligence import radiant_stats_table
            self._radiant_stats_cache = radiant_stats_table(self.catalog)
        return self._radiant_stats_cache or {}

    def _get_craftable_stats(self) -> dict:
        if self._craftable_stats_cache is None and self.catalog:
            from ..item_intelligence import craftable_stats_table
            self._craftable_stats_cache = craftable_stats_table(self.catalog)
        return self._craftable_stats_cache or {}

    def _refresh_artifacts_view(self):
        if not self.catalog:
            return
        from ..artifacts import best_artifacts_for_comp
        from ..comp_library import CompLibrary

        # 1) Refresh Locked-Comp Top 5 Artifacts strip
        _clear_layout(self.art_locked_layout)
        target_id = self.get_target_comp() if self.get_target_comp else None
        comp_det = None
        if target_id:
            for src in ("metatft", "academy", "custom"):
                try:
                    lib = CompLibrary(self.catalog, src)
                    comp_det = lib.details(target_id)
                    if comp_det:
                        break
                except Exception:
                    continue
        if comp_det:
            top_arts = best_artifacts_for_comp(self.catalog, comp_det, limit=5)
            if top_arts:
                hdr = QLabel(f"★ 当前锁阵【{comp_det['name']}】最馋神器 Top {len(top_arts)}（已过滤版本弱势陷阱）")
                hdr.setFont(qfont(10, True))
                hdr.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
                self.art_locked_layout.addWidget(hdr)
                row = QHBoxLayout()
                row.setSpacing(6)
                for a in top_arts:
                    chip = GlassCard(radius=8, clickable=True)
                    chl = QHBoxLayout(chip)
                    chl.setContentsMargins(7, 5, 7, 5)
                    chl.setSpacing(6)
                    pix = self.icon_cache.get(a["id"], 26, item=True, radius=5)
                    if pix:
                        ic = QLabel()
                        ic.setPixmap(pix)
                        ic.setFixedSize(26, 26)
                        chl.addWidget(ic)
                    txt = QVBoxLayout()
                    txt.setSpacing(1)
                    nm = QLabel(f"{a['name']} ({a.get('grade_label', a['tier'])} {a['avg']:.2f})")
                    nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
                    txt.addWidget(nm)
                    rep = f"替{a['replaces_name']}" if a.get("replaces_name") else a.get("fit_tag", "")
                    sub = QLabel(f"给 {a.get('holder_name', '')} · {rep}")
                    sub.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 10px;")
                    txt.addWidget(sub)
                    chl.addLayout(txt)
                    chip.clicked.connect(lambda aid=a["id"]: self._select_artifact(aid))
                    row.addWidget(chip, 1)
                self.art_locked_layout.addLayout(row)
                self.art_locked_card.show()
            else:
                self.art_locked_card.hide()
        else:
            self.art_locked_card.hide()

        self._refresh_artifacts_list()

    def _grade_colors(self, grade: str) -> tuple[str, str, str]:
        if grade == "commit":
            return GOLD_BRIGHT_HEX, "rgba(229,197,122,0.22)", "rgba(229,197,122,0.55)"
        if grade == "strong":
            return SUCCESS_HEX, "rgba(72,199,142,0.16)", "rgba(72,199,142,0.42)"
        if grade == "specialist":
            return WARN_HEX, WARN_BG, "rgba(255,184,108,0.45)"
        if grade == "weak":
            return DANGER_HEX, "rgba(242,116,116,0.16)", "rgba(242,116,116,0.45)"
        return FG_SOFT_HEX, "rgba(154,163,184,0.12)", "rgba(154,163,184,0.32)"

    def _refresh_artifacts_list(self):
        _clear_layout(self.art_list_layout)
        query = (self.art_search.text() if hasattr(self, "art_search") else "").strip().casefold()
        mode = self._artifact_mode

        if mode == "radiants":
            self._refresh_radiants_list(query)
            return
        if mode == "craftables":
            self._refresh_craftables_list(query)
            return

        tbl = self._get_artifact_stats()
        role_f = self._artifact_role_filter

        rows = sorted(tbl.values(), key=lambda r: (-float(r.get("power_score", 0.5)), r["avg"], r["name"]))
        visible = []
        for r in rows:
            if role_f in ("commit", "strong", "specialist", "weak"):
                if r.get("power_grade") != role_f:
                    continue
            elif role_f != "all":
                if role_f == "carry_ad" and r["role"] not in ("carry_ad", "carry_as"):
                    continue
                elif role_f != "carry_ad" and r["role"] != role_f:
                    continue
            if query:
                champ_names = " ".join(self.catalog.name(u) for u in r.get("champions") or ())
                hay = f"{r['name']} {r['tag']} {r['tip']} {r.get('grade_label', '')} {champ_names}".casefold()
                if query not in hay and query not in ui_text(hay).casefold():
                    continue
            visible.append(r)

        if not visible:
            empty = QLabel("未找到匹配的神器，请尝试其他关键词或切换分类。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 28px 10px; font-size: 12px;")
            self.art_list_layout.addWidget(empty)
            self.art_list_layout.addStretch(1)
            return

        if self._selected_artifact_id not in {r["id"] for r in visible}:
            self._selected_artifact_id = visible[0]["id"]

        for r in visible:
            is_sel = (r["id"] == self._selected_artifact_id)
            card = GlassCard(radius=10, active=is_sel, clickable=True)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(8)
            pix = self.icon_cache.get(r["id"], 30, item=True, radius=6)
            if pix:
                ic = QLabel()
                ic.setPixmap(pix)
                ic.setFixedSize(30, 30)
                cl.addWidget(ic)
            mid = QVBoxLayout()
            mid.setSpacing(2)
            nr = QHBoxLayout()
            nr.setSpacing(5)
            nl = QLabel(r["name"])
            nl.setFont(qfont(10, True))
            nl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if is_sel else FG_HEX};")
            nr.addWidget(nl)
            gc, gbg, gbd = self._grade_colors(r.get("power_grade", "situational"))
            nr.addWidget(pill_badge(r.get("grade_label", f"{r['tier']}级"), color=gc, bg=gbg, border=gbd))
            if r.get("academy_tier"):
                nr.addWidget(pill_badge(f"专家{r['academy_tier']}", color=FG_SOFT_HEX))
            nr.addStretch(1)
            mid.addLayout(nr)
            emp_nms = [u["unit_name"] for u in (r.get("empirical_units") or [])[:3]]
            sub_txt = f"实证Top10：{'、'.join(emp_nms)} · {r['tag']}" if emp_nms else r["tag"]
            tl = QLabel(sub_txt)
            tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10.5px;")
            mid.addWidget(tl)
            cl.addLayout(mid, 1)

            sc = QVBoxLayout()
            sc.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            sc.setSpacing(1)
            al = QLabel(f"均名 {r['avg']:.2f}")
            al.setFont(qfont(10, True))
            al.setStyleSheet(f"color: {gc};")
            sc.addWidget(al)
            wl = QLabel(f"前四 {r['top4']*100:.1f}% · 吃鸡 {r['win']*100:.1f}%")
            wl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            sc.addWidget(wl)
            cl.addLayout(sc)

            card.clicked.connect(lambda aid=r["id"]: self._select_artifact(aid))
            self.art_list_layout.addWidget(card)
        self.art_list_layout.addStretch(1)
        self._render_artifact_detail(self._selected_artifact_id)

    def _refresh_radiants_list(self, query: str):
        tbl = self._get_radiant_stats()
        rows = sorted(tbl.values(), key=lambda r: (-float(r["power_score"]), r["avg"], r["name"]))
        visible = [r for r in rows if not query or query in f"{r['name']} {r['tip']} {r['tier']}".casefold()]
        if not visible:
            empty = QLabel("未找到匹配的光明装。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 28px 10px;")
            self.art_list_layout.addWidget(empty)
            self.art_list_layout.addStretch(1)
            return
        if self._selected_radiant_id not in {r["id"] for r in visible}:
            self._selected_radiant_id = visible[0]["id"]
        for r in visible:
            is_sel = (r["id"] == self._selected_radiant_id)
            card = GlassCard(radius=10, active=is_sel, clickable=True)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(8)
            pix = self.icon_cache.get(r["id"], 30, item=True, radius=6)
            if pix:
                ic = QLabel()
                ic.setPixmap(pix)
                ic.setFixedSize(30, 30)
                cl.addWidget(ic)
            mid = QVBoxLayout()
            mid.setSpacing(2)
            nr = QHBoxLayout()
            nr.setSpacing(5)
            nl = QLabel(r["name"])
            nl.setFont(qfont(10, True))
            nl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if is_sel else FG_HEX};")
            nr.addWidget(nl)
            tc = GOLD_BRIGHT_HEX if r["tier"] == "S" else (SUCCESS_HEX if r["tier"] == "A" else (DANGER_HEX if r["tier"] == "C" else FG_SOFT_HEX))
            nr.addWidget(pill_badge(f"综合{r['tier']}", color=tc))
            if r.get("academy_tier"):
                nr.addWidget(pill_badge(f"专家{r['academy_tier']}", color=FG_SOFT_HEX))
            nr.addStretch(1)
            mid.addLayout(nr)
            tl = QLabel(f"前四 {r['top4']*100:.1f}% · 吃鸡 {r['win']*100:.1f}% · 样本 {r['count']:,}")
            tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            mid.addWidget(tl)
            cl.addLayout(mid, 1)
            al = QLabel(f"均名 {r['avg']:.2f}")
            al.setFont(qfont(10, True))
            al.setStyleSheet(f"color: {tc};")
            cl.addWidget(al)
            card.clicked.connect(lambda rid=r["id"]: self._select_radiant(rid))
            self.art_list_layout.addWidget(card)
        self.art_list_layout.addStretch(1)
        self._render_radiant_detail(self._selected_radiant_id)

    def _select_radiant(self, rid: str):
        self._selected_radiant_id = rid
        self._refresh_artifacts_list()

    def _render_radiant_detail(self, rid: str | None):
        _clear_layout(self.art_detail_layout)
        r = self._get_radiant_stats().get(rid) if rid else None
        if not r:
            return
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QHBoxLayout(hcard)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(12)
        pix = self.icon_cache.get(r["id"], 48, item=True, radius=8)
        if pix:
            ic = QLabel()
            ic.setPixmap(pix)
            ic.setFixedSize(48, 48)
            hl.addWidget(ic)
        hcol = QVBoxLayout()
        hcol.setSpacing(4)
        nm = QLabel(r["name"])
        nm.setFont(qfont(13, True))
        nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hcol.addWidget(nm)
        ac_s = f"专家 {r['academy_tier']} 级" if r.get("academy_tier") else "无专家评级"
        st = QLabel(f"双源综合 {r['tier']} 级（得分 {r['power_score']*100:.0f}/100） · MetaTFT 均名 {r['avg']:.2f} · {ac_s}")
        st.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        hcol.addWidget(st)
        st2 = QLabel(f"前四率 {r['top4']*100:.1f}% · 吃鸡率 {r['win']*100:.1f}% · 全服样本 {r['count']:,}")
        st2.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        hcol.addWidget(st2)
        hl.addLayout(hcol, 1)
        self.art_detail_layout.addWidget(hcard)

        tcard = GlassCard(radius=11, clickable=False, tone="gold" if r["tier"] == "S" else None)
        tl = QVBoxLayout(tcard)
        tl.setContentsMargins(12, 10, 12, 10)
        tl.setSpacing(6)
        th = QLabel("★ 双源实测结论（已淘汰手写表，全员同阶段无幸存者偏差）")
        th.setFont(qfont(10, True))
        th.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        tl.addWidget(th)
        tip_l = QLabel(r["tip"])
        tip_l.setWordWrap(True)
        tip_l.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; font-weight: 600;")
        tl.addWidget(tip_l)
        if r.get("description"):
            dl = QLabel("属性效果：" + r["description"])
            dl.setWordWrap(True)
            dl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            tl.addWidget(dl)
        self.art_detail_layout.addWidget(tcard)
        self.art_detail_layout.addStretch(1)

    def _refresh_craftables_list(self, query: str):
        tbl = self._get_craftable_stats()
        tier_ord = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
        rows = sorted(tbl.values(), key=lambda r: (tier_ord.get(r["tier"], 9), -r["usage"], r["name"]))
        visible = [r for r in rows if not query or query in f"{r['name']} {' '.join(r['recipe_names'])} {r['tier']}".casefold()]
        if not visible:
            empty = QLabel("未找到匹配的常规成装。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 28px 10px;")
            self.art_list_layout.addWidget(empty)
            self.art_list_layout.addStretch(1)
            return
        if self._selected_craftable_id not in {r["id"] for r in visible}:
            self._selected_craftable_id = visible[0]["id"]
        for r in visible:
            is_sel = (r["id"] == self._selected_craftable_id)
            card = GlassCard(radius=10, active=is_sel, clickable=True)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(8)
            pix = self.icon_cache.get(r["id"], 30, item=True, radius=6)
            if pix:
                ic = QLabel()
                ic.setPixmap(pix)
                ic.setFixedSize(30, 30)
                cl.addWidget(ic)
            mid = QVBoxLayout()
            mid.setSpacing(2)
            nr = QHBoxLayout()
            nr.setSpacing(5)
            nl = QLabel(r["name"])
            nl.setFont(qfont(10, True))
            nl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if is_sel else FG_HEX};")
            nr.addWidget(nl)
            tc = GOLD_BRIGHT_HEX if r["tier"] == "S" else (SUCCESS_HEX if r["tier"] == "A" else DANGER_HEX)
            nr.addWidget(pill_badge(f"专家{r['tier']}级", color=tc))
            nr.addStretch(1)
            mid.addLayout(nr)
            tl = QLabel(f"配方：{' + '.join(r['recipe_names'])} · {r['usage']}套主流阵核心使用")
            tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            mid.addWidget(tl)
            cl.addLayout(mid, 1)
            ql = QLabel(f"平替权重 {int(r['sub_quality']*100)}%")
            ql.setStyleSheet(f"color: {tc}; font-size: 10.5px; font-weight: 700;")
            cl.addWidget(ql)
            card.clicked.connect(lambda cid=r["id"]: self._select_craftable(cid))
            self.art_list_layout.addWidget(card)
        self.art_list_layout.addStretch(1)
        self._render_craftable_detail(self._selected_craftable_id)

    def _select_craftable(self, cid: str):
        self._selected_craftable_id = cid
        self._refresh_artifacts_list()

    def _render_craftable_detail(self, cid: str | None):
        _clear_layout(self.art_detail_layout)
        r = self._get_craftable_stats().get(cid) if cid else None
        if not r:
            return
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QHBoxLayout(hcard)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(12)
        pix = self.icon_cache.get(r["id"], 48, item=True, radius=8)
        if pix:
            ic = QLabel()
            ic.setPixmap(pix)
            ic.setFixedSize(48, 48)
            hl.addWidget(ic)
        hcol = QVBoxLayout()
        hcol.setSpacing(4)
        nm = QLabel(r["name"])
        nm.setFont(qfont(13, True))
        nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hcol.addWidget(nm)
        st = QLabel(f"TFT Academy 专家评级：{r['tier']} 级 · 合成配方：{' + '.join(r['recipe_names'])} · {r['usage']}套主流阵使用")
        st.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        hcol.addWidget(st)
        hl.addLayout(hcol, 1)
        self.art_detail_layout.addWidget(hcard)

        tcard = GlassCard(radius=11, clickable=False, tone="gold" if r["tier"] == "S" else None)
        tl = QVBoxLayout(tcard)
        tl.setContentsMargins(12, 10, 12, 10)
        tl.setSpacing(6)
        th = QLabel("★ 防幸存者偏差说明与实战定位")
        th.setFont(qfont(10, True))
        th.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        tl.addWidget(th)
        tip_l = QLabel(r["tip"])
        tip_l.setWordWrap(True)
        tip_l.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; font-weight: 600;")
        tl.addWidget(tip_l)
        note_l = QLabel("普通成装不裸用全局均名（避免后期选秀白嫖造成水银/反甲虚高），改由冠军专家评级 + 目标阵内实测 Delta 联合判定。")
        note_l.setWordWrap(True)
        note_l.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10.5px;")
        tl.addWidget(note_l)
        if r.get("description"):
            dl = QLabel("属性效果：" + r["description"])
            dl.setWordWrap(True)
            dl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            tl.addWidget(dl)
        self.art_detail_layout.addWidget(tcard)
        self.art_detail_layout.addStretch(1)

    def _select_artifact(self, artifact_id: str):
        self._selected_artifact_id = artifact_id
        self._artifact_mode = "artifacts"
        if hasattr(self, "art_mode_switch"):
            self.art_mode_switch.set_value("artifacts")
        self._refresh_artifacts_list()

    def _render_artifact_detail(self, artifact_id: str | None):
        _clear_layout(self.art_detail_layout)
        tbl = self._get_artifact_stats()
        r = tbl.get(artifact_id) if artifact_id else None
        if not r:
            return
        from ..artifacts import _best_comps_for_artifact

        grade = r.get("power_grade", "situational")
        gc, gbg, gbd = self._grade_colors(grade)

        # Header card
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QHBoxLayout(hcard)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(12)
        pix = self.icon_cache.get(r["id"], 48, item=True, radius=8)
        if pix:
            ic = QLabel()
            ic.setPixmap(pix)
            ic.setFixedSize(48, 48)
            ic.setStyleSheet(f"border: 1.5px solid {gc}; border-radius: 8px;")
            hl.addWidget(ic)
        hcol = QVBoxLayout()
        hcol.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(8)
        nm = QLabel(r["name"])
        nm.setFont(qfont(13, True))
        nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(nm)
        top.addWidget(pill_badge(f"{r.get('grade_label', r['tier'])} · 均名 {r['avg']:.2f}", color=gc, bg=gbg, border=gbd))
        if r.get("academy_tier"):
            top.addWidget(pill_badge(f"专家 {r['academy_tier']} 级", color=FG_SOFT_HEX))
        top.addStretch(1)
        hcol.addLayout(top)
        st = QLabel(
            f"双源综合 {int(round(r.get('power_score', 0.5)*100))}/100  ·  "
            f"前四 {r['top4']*100:.1f}%  ·  吃鸡 {r['win']*100:.1f}%  ·  样本 {r['count']:,}"
        )
        st.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        hcol.addWidget(st)
        hl.addLayout(hcol, 1)
        self.art_detail_layout.addWidget(hcard)

        # Dual-source verdict + practical S19 tip
        tcard = GlassCard(radius=11, clickable=False, tone="gold" if grade == "commit" else None)
        tl = QVBoxLayout(tcard)
        tl.setContentsMargins(12, 10, 12, 10)
        tl.setSpacing(5)
        th = QLabel("★ 双源数据定性结论与实战要点")
        th.setFont(qfont(10, True))
        th.setStyleSheet(f"color: {gc};")
        tl.addWidget(th)
        verdict_lbl = QLabel(r.get("verdict_unlocked") or r["tag"])
        verdict_lbl.setWordWrap(True)
        verdict_lbl.setStyleSheet(f"color: {gc}; font-size: 12px; font-weight: 700;")
        tl.addWidget(verdict_lbl)
        if r.get("tip"):
            tip_lbl = QLabel("机制思路：" + r["tip"])
            tip_lbl.setWordWrap(True)
            tip_lbl.setStyleSheet(f"color: {FG_HEX}; font-size: 11.5px;")
            tl.addWidget(tip_lbl)
        if r.get("description"):
            dl = QLabel("属性效果：" + r["description"])
            dl.setWordWrap(True)
            dl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            tl.addWidget(dl)
        self.art_detail_layout.addWidget(tcard)

        # Empirical MetaTFT Top-10 holders (distinct from theoretical candidates!)
        emp_units = r.get("empirical_units") or []
        if emp_units:
            ecard = GlassCard(radius=11, clickable=False, tone="gold")
            ecl = QVBoxLayout(ecard)
            ecl.setContentsMargins(12, 10, 12, 10)
            ecl.setSpacing(8)
            eh = QLabel("★ MetaTFT 实证 Top-10 出装英雄（真实对局高频/高胜率实锤）")
            eh.setFont(qfont(10, True))
            eh.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            ecl.addWidget(eh)
            erow = QHBoxLayout()
            erow.setSpacing(10)
            for eu in emp_units[:6]:
                uid = eu["unit_id"]
                c_ent = (self.catalog.entities.get("champions") or {}).get(uid) or {}
                u_obj = {"id": uid, "name": f"{eu['unit_name']} #{eu['rank']}", "cost": c_ent.get("cost", c_ent.get("tier", 1))}
                erow.addWidget(ChampionPortrait(u_obj, self.icon_cache, size=42, show_name=True))
            erow.addStretch(1)
            ecl.addLayout(erow)
            self.art_detail_layout.addWidget(ecard)

        # Theoretical / domain S19 Champions
        emp_id_set = set(r.get("empirical_unit_ids") or ())
        extra_champs = [u for u in (r.get("champions") or []) if u not in emp_id_set]
        if extra_champs:
            ccard = GlassCard(radius=11, clickable=False)
            ccl = QVBoxLayout(ccard)
            ccl.setContentsMargins(12, 10, 12, 10)
            ccl.setSpacing(8)
            ch = QLabel("◆ 理论机制适配英雄（未进全服 Top-10，仅作锁阵内参考）")
            ch.setFont(qfont(10, True))
            ch.setStyleSheet(f"color: {FG_SOFT_HEX};")
            ccl.addWidget(ch)
            prow = QHBoxLayout()
            prow.setSpacing(10)
            for uid in extra_champs[:6]:
                c_ent = (self.catalog.entities.get("champions") or {}).get(uid) or {}
                u_obj = {"id": uid, "name": self.catalog.name(uid), "cost": c_ent.get("cost", c_ent.get("tier", 1))}
                prow.addWidget(ChampionPortrait(u_obj, self.icon_cache, size=40, show_name=True))
            prow.addStretch(1)
            ccl.addLayout(prow)
            self.art_detail_layout.addWidget(ccard)

        # Standard items this artifact substitutes for
        replaces = r.get("replaces") or []
        if replaces:
            rcard = GlassCard(radius=11, clickable=False)
            rcl = QVBoxLayout(rcard)
            rcl.setContentsMargins(12, 9, 12, 9)
            rcl.setSpacing(6)
            rh = QLabel("◆ 可替代以下常规神装（锁阵时自动抵扣进度）")
            rh.setFont(qfont(10, True))
            rh.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            rcl.addWidget(rh)
            irow = QHBoxLayout()
            irow.setSpacing(8)
            for iid in replaces[:4]:
                pix_i = self.icon_cache.get(iid, 26, item=True, radius=5)
                if pix_i:
                    ic = QLabel()
                    ic.setPixmap(pix_i)
                    ic.setFixedSize(26, 26)
                    irow.addWidget(ic)
                il = QLabel(self.catalog.name(iid))
                il.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
                irow.addWidget(il)
            irow.addStretch(1)
            rcl.addLayout(irow)
            self.art_detail_layout.addWidget(rcard)

        # Recommended pivot comps (strictly gated by power_grade!)
        if grade == "weak":
            wcard = GlassCard(radius=11, clickable=False)
            wl = QVBoxLayout(wcard)
            wl.setContentsMargins(12, 10, 12, 10)
            wh = QLabel("◆ 定阵建议：不建议围绕此神器定阵")
            wh.setFont(qfont(10, True))
            wh.setStyleSheet(f"color: {DANGER_HEX};")
            wl.addWidget(wh)
            wb = QLabel("该神器当前版本双源数据偏弱且无英雄实证进前 10，开四选一时优先选择 T0/T1 强神器；若被迫拿到仅作过渡补位。")
            wb.setWordWrap(True)
            wb.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
            wl.addWidget(wb)
            self.art_detail_layout.addWidget(wcard)
        else:
            pivots = _best_comps_for_artifact(self.catalog, r["id"], r, source="metatft", limit=4)
            if pivots:
                pcard = GlassCard(radius=11, clickable=False)
                pcl = QVBoxLayout(pcard)
                pcl.setContentsMargins(12, 10, 12, 10)
                pcl.setSpacing(6)
                ph_txt = {
                    "commit": "◆ 拿到这件定阵级神器 · 推荐直通阵容",
                    "strong": "◆ 顺手参考阵容（打工/补强好用，不必强定阵）",
                    "specialist": "◆ 仅限以下实证特化阵容可发挥价值",
                }.get(grade, "◆ 常规参考阵容（仅作补位过渡）")
                ph = QLabel(ph_txt)
                ph.setFont(qfont(10, True))
                ph.setStyleSheet(f"color: {gc};")
                pcl.addWidget(ph)
                for p in pivots:
                    pr = QHBoxLayout()
                    pr.setSpacing(8)
                    rep_s = f"（替 {p['replaces_name']}）" if p.get("replaces_name") else ""
                    emp_tag = " [实证Top10]" if p.get("emp_hit") else ""
                    pl = QLabel(f"<b>{p['name']}</b>  ·  均名 {p['avg']:.2f}  ·  给{p['holder_role']} {p['holder_name']}{rep_s}{emp_tag}")
                    pl.setWordWrap(True)
                    pl.setStyleSheet(f"color: {FG_HEX}; font-size: 11.5px;")
                    pr.addWidget(pl, 1)
                    if self.on_lock_comp:
                        lb = QPushButton("锁定此阵")
                        lb.setProperty("variant", "gold")
                        lb.setFixedHeight(26)
                        lb.clicked.connect(lambda _=False, cid=p["id"]: self.on_lock_comp(cid))
                        pr.addWidget(lb)
                    pcl.addLayout(pr)
                self.art_detail_layout.addWidget(pcard)

        self.art_detail_layout.addStretch(1)

    # =====================================================================
    # TAB 5: S19 EMBLEM INTELLIGENCE & PIVOT SIMULATOR (ALL 22 EMBLEMS)
    # =====================================================================

    def _build_emblems_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.emb_search = QLineEdit()
        self.emb_search.setPlaceholderText("搜索纹章 / 羁绊名称 / 合成散件（如：舞者、护卫、K/DA、经纪人）…")
        self.emb_search.textChanged.connect(lambda _: self._refresh_emblems_list())
        bar.addWidget(self.emb_search, 1)

        self.emb_filter_switch = SegmentedSwitch(
            {
                "all": "全部 22 纹章",
                "craftable": "可合成",
                "uncraftable": "不可合成",
                "delta": "有实测Delta",
            },
            initial="all",
        )
        self.emb_filter_switch.changed.connect(self._set_emblem_filter)
        bar.addWidget(self.emb_filter_switch)
        root.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_inner = QWidget()
        left_inner.setStyleSheet("background: transparent;")
        self.emb_list_layout = QVBoxLayout(left_inner)
        self.emb_list_layout.setContentsMargins(0, 2, 6, 8)
        self.emb_list_layout.setSpacing(6)
        left_scroll.setWidget(left_inner)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_inner = QWidget()
        right_inner.setStyleSheet("background: transparent;")
        self.emb_detail_layout = QVBoxLayout(right_inner)
        self.emb_detail_layout.setContentsMargins(6, 2, 4, 8)
        self.emb_detail_layout.setSpacing(10)
        right_scroll.setWidget(right_inner)

        splitter.addWidget(left_scroll)
        splitter.addWidget(right_scroll)
        splitter.setSizes([450, 590])
        root.addWidget(splitter, 1)
        return page

    def _set_emblem_filter(self, fkey: str):
        self._emblem_filter = fkey
        self._refresh_emblems_list()

    def _get_emblem_stats(self) -> dict:
        if self._emblem_stats_cache is None and self.catalog:
            from ..item_intelligence import emblem_stats_table
            self._emblem_stats_cache = emblem_stats_table(self.catalog)
        return self._emblem_stats_cache or {}

    def _refresh_emblems_view(self):
        if not self.catalog:
            return
        self._refresh_emblems_list()

    def _refresh_emblems_list(self):
        _clear_layout(self.emb_list_layout)
        tbl = self._get_emblem_stats()
        query = (self.emb_search.text() if hasattr(self, "emb_search") else "").strip().casefold()
        fk = self._emblem_filter

        rows = sorted(tbl.values(), key=lambda r: (-float(r["power_score"]), r["avg"], r["name"]))
        visible = []
        for r in rows:
            if fk == "craftable" and not r.get("craftable"):
                continue
            if fk == "uncraftable" and r.get("craftable"):
                continue
            if fk == "delta" and not r.get("empirical_builds"):
                continue
            if query:
                hay = f"{r['name']} {r['trait_name']} {' '.join(r.get('recipe_names') or ())}".casefold()
                if query not in hay:
                    continue
            visible.append(r)

        if not visible:
            empty = QLabel("未找到匹配的纹章。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 28px 10px;")
            self.emb_list_layout.addWidget(empty)
            self.emb_list_layout.addStretch(1)
            return

        if self._selected_emblem_id not in {r["id"] for r in visible}:
            self._selected_emblem_id = visible[0]["id"]

        for r in visible:
            is_sel = (r["id"] == self._selected_emblem_id)
            card = GlassCard(radius=10, active=is_sel, clickable=True)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(8)
            pix = self.icon_cache.get(r["id"], 30, item=True, radius=6)
            if pix:
                ic = QLabel()
                ic.setPixmap(pix)
                ic.setFixedSize(30, 30)
                cl.addWidget(ic)
            mid = QVBoxLayout()
            mid.setSpacing(2)
            nr = QHBoxLayout()
            nr.setSpacing(5)
            nl = QLabel(r["name"])
            nl.setFont(qfont(10, True))
            nl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if is_sel else FG_HEX};")
            nr.addWidget(nl)
            tc = GOLD_BRIGHT_HEX if r["tier"] == "S" else (SUCCESS_HEX if r["tier"] == "A" else (DANGER_HEX if r["tier"] == "C" else FG_SOFT_HEX))
            nr.addWidget(pill_badge(f"综合{r['tier']}", color=tc))
            if r.get("academy_tier"):
                nr.addWidget(pill_badge(f"专家{r['academy_tier']}", color=FG_SOFT_HEX))
            if r.get("survivorship_biased"):
                nr.addWidget(pill_badge("史密奇偏差", color=WARN_HEX, bg=WARN_BG, border="rgba(255,184,108,0.45)"))
            elif isinstance(r.get("best_delta"), (int, float)):
                nr.addWidget(pill_badge(f"Δ{r['best_delta']:+.2f}", color=SUCCESS_HEX, bg=SUCCESS_BG, border="rgba(72,199,142,0.45)"))
            nr.addStretch(1)
            mid.addLayout(nr)
            rec_s = " + ".join(r["recipe_names"]) if r.get("craftable") else "不可合成（纹章之书/海克斯）"
            tl = QLabel(rec_s)
            tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            mid.addWidget(tl)
            cl.addLayout(mid, 1)

            sc = QVBoxLayout()
            sc.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            sc.setSpacing(1)
            al = QLabel(f"均名 {r['avg']:.2f}")
            al.setFont(qfont(10, True))
            al.setStyleSheet(f"color: {tc};")
            sc.addWidget(al)
            wl = QLabel(f"前四 {r['top4']*100:.1f}%")
            wl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            sc.addWidget(wl)
            cl.addLayout(sc)

            card.clicked.connect(lambda eid=r["id"]: self._select_emblem(eid))
            self.emb_list_layout.addWidget(card)
        self.emb_list_layout.addStretch(1)
        self._render_emblem_detail(self._selected_emblem_id)

    def _select_emblem(self, eid: str):
        self._selected_emblem_id = eid
        self._refresh_emblems_list()

    def _render_emblem_detail(self, eid: str | None):
        _clear_layout(self.emb_detail_layout)
        tbl = self._get_emblem_stats()
        r = tbl.get(eid) if eid else None
        if not r:
            return
        from ..comp_library import CompLibrary
        from ..item_intelligence import best_comps_for_emblem, evaluate_emblem_for_comp

        tc = GOLD_BRIGHT_HEX if r["tier"] == "S" else (SUCCESS_HEX if r["tier"] == "A" else (DANGER_HEX if r["tier"] == "C" else FG_SOFT_HEX))

        # 1) Header card
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QHBoxLayout(hcard)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(12)
        pix = self.icon_cache.get(r["id"], 48, item=True, radius=8)
        if pix:
            ic = QLabel()
            ic.setPixmap(pix)
            ic.setFixedSize(48, 48)
            ic.setStyleSheet(f"border: 1.5px solid {tc}; border-radius: 8px;")
            hl.addWidget(ic)
        hcol = QVBoxLayout()
        hcol.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(8)
        nm = QLabel(r["name"])
        nm.setFont(qfont(13, True))
        nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(nm)
        top.addWidget(pill_badge(f"综合 {r['tier']} 级 · 均名 {r['avg']:.2f}", color=tc))
        if r.get("academy_tier"):
            top.addWidget(pill_badge(f"专家 {r['academy_tier']} 级", color=FG_SOFT_HEX))
        top.addStretch(1)
        hcol.addLayout(top)
        bps_s = "/".join(str(b) for b in (r.get("breakpoints") or ()))
        rec_s = " + ".join(r["recipe_names"]) if r.get("craftable") else "不可合成（纹章之书 / 专属海克斯）"
        st = QLabel(f"羁绊：{r['trait_name']}（档位 {bps_s or '-'}）  ·  获取：{rec_s}")
        st.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        hcol.addWidget(st)
        st2 = QLabel(f"前四率 {r['top4']*100:.1f}%  ·  吃鸡率 {r['win']*100:.1f}%  ·  样本 {r['count']:,}")
        st2.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        hcol.addWidget(st2)
        hl.addLayout(hcol, 1)
        self.emb_detail_layout.addWidget(hcard)

        # 1.5) Survivorship Bias warning card when MetaTFT raw avg is inflated by Smeech Lv9 prints
        if r.get("bias_note"):
            bcard = GlassCard(radius=11, clickable=False)
            bl_lay = QVBoxLayout(bcard)
            bl_lay.setContentsMargins(12, 9, 12, 9)
            bl_lay.setSpacing(4)
            bh = QLabel("⚠️ 史密奇 / 后期幸存者偏差纠偏提示")
            bh.setFont(qfont(10, True))
            bh.setStyleSheet(f"color: {WARN_HEX};")
            bl_lay.addWidget(bh)
            bt = QLabel(r["bias_note"])
            bt.setWordWrap(True)
            bt.setStyleSheet(f"color: {FG_HEX}; font-size: 11.5px;")
            bl_lay.addWidget(bt)
            self.emb_detail_layout.addWidget(bcard)

        # 2) Empirical MetaTFT Delta builds
        emp_b = r.get("empirical_builds") or []
        if emp_b:
            ecard = GlassCard(radius=11, clickable=False, tone="gold")
            ecl = QVBoxLayout(ecard)
            ecl.setContentsMargins(12, 10, 12, 10)
            ecl.setSpacing(6)
            eh = QLabel("★ MetaTFT 实测质变 Delta（真实对局名次提升实证）")
            eh.setFont(qfont(10, True))
            eh.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            ecl.addWidget(eh)
            for b in emp_b[:4]:
                sm_tag = f" <span style='color:{WARN_HEX};'>[含9级史密奇偏差]</span>" if b.get("smeech_biased") else ""
                bl = QLabel(
                    f"<b>{b['comp_name']}</b> · 携带者 <b>{b['unit_name']}</b> · "
                    f"均名 <b>{b['avg']:.2f}</b> · <span style='color:{SUCCESS_HEX};'><b>Δ{b['delta']:+.2f}</b></span>"
                    f"（{b['count']:,} 场）{sm_tag}"
                )
                bl.setWordWrap(True)
                bl.setStyleSheet(f"color: {FG_HEX}; font-size: 11.5px;")
                ecl.addWidget(bl)
            self.emb_detail_layout.addWidget(ecard)

        # 3) Interactive Target-Comp Breakpoint & Holder Simulator
        sim_card = GlassCard(radius=11, clickable=False)
        sl = QVBoxLayout(sim_card)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(6)
        sh = QLabel("◆ 目标阵容实时模拟器（测算给谁穿 / 跨几羁绊 / 可下哪张低费）")
        sh.setFont(qfont(10, True))
        sh.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        sl.addWidget(sh)

        combo = QComboBox()
        lib = CompLibrary(self.catalog, "metatft")
        all_entries = lib.entries("placement", limit=None)
        locked_id = self.get_target_comp() if self.get_target_comp else None
        sel_idx = 0
        for idx, ent in enumerate(all_entries):
            combo.addItem(f"{ent['name']}", ent["id"])
            if locked_id and str(ent["id"]) == str(locked_id):
                sel_idx = idx
        sim_out = QLabel()
        sim_out.setWordWrap(True)
        sim_out.setStyleSheet(f"color: {FG_HEX}; font-size: 11.5px; padding: 4px 2px;")

        def _update_sim():
            cid = combo.currentData()
            det = lib.details(cid) if cid else None
            ev_s = evaluate_emblem_for_comp(self.catalog, r["id"], det, emblem_table=tbl)
            tag = ev_s.get("fit_tag") or "评估"
            extra = f"\n{ev_s['advice_line']}" if ev_s.get("advice_line") else ""
            sim_out.setText(f"[{tag}] {ev_s['summary']}{extra}")

        combo.currentIndexChanged.connect(lambda _: _update_sim())
        if combo.count() > 0:
            combo.setCurrentIndex(sel_idx)
            _update_sim()
        sl.addWidget(combo)
        sl.addWidget(sim_out)
        self.emb_detail_layout.addWidget(sim_card)

        # 4) Best Pivot Comps Top 5 (with 1-click lock!)
        pivots = best_comps_for_emblem(self.catalog, r["id"], source="metatft", limit=5, emblem_table=tbl)
        if pivots:
            pcard = GlassCard(radius=11, clickable=False)
            pcl = QVBoxLayout(pcard)
            pcl.setContentsMargins(12, 10, 12, 10)
            pcl.setSpacing(6)
            ph = QLabel("◆ 拿到此纹章 · 最强直通阵容 Top 5")
            ph.setFont(qfont(10, True))
            ph.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            pcl.addWidget(ph)
            for p in pivots:
                pr = QHBoxLayout()
                pr.setSpacing(8)
                src_tag = " [专家阵]" if p.get("source") == "academy" else ""
                pl = QLabel(f"<b>{p['name']}</b>{src_tag} · 均名 {p['avg']:.2f}<br><span style='color:{FG_SOFT_HEX};'>{p['summary']}</span>")
                pl.setWordWrap(True)
                pl.setStyleSheet(f"color: {FG_HEX}; font-size: 11px;")
                pr.addWidget(pl, 1)
                if self.on_lock_comp:
                    lb = QPushButton("锁定此阵")
                    lb.setProperty("variant", "gold")
                    lb.setFixedHeight(26)
                    lb.clicked.connect(lambda _=False, cid=p["id"]: self.on_lock_comp(cid))
                    pr.addWidget(lb)
                pcl.addLayout(pr)
            self.emb_detail_layout.addWidget(pcard)

        self.emb_detail_layout.addStretch(1)
