"""Scheme B Frosted Glass in-game overlay and non-activating hover/pinned detail popup."""
from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget,
)
from .localized import QLabel, QPushButton
from ..tw_text import ui_text

from .. import diagnostics as debug
from ..overlay_model import DEFAULT_OVERLAY_PREFS, load_overlay_prefs, save_overlay_prefs
from .theme import (
    BG_HEX, FG_HEX, FG_SOFT_HEX, GOLD_BRIGHT_HEX, GOLD_DIM_HEX, GOLD_HEX, MUTED_HEX,
    SUCCESS_BG, SUCCESS_HEX, WARN_BG, WARN_HEX,
    brand_pixmap, configure_overlay_win32, qfont, show_overlay_noactivate,
)
from .widgets import (
    ChampionPortrait, GlassCard, GlassSurface, HexBoardWidget,
    QtIconCache, SegmentedSwitch, pill_badge,
)


OVERLAY_TEXT_WIDTH = 320
OVERLAY_RICH_WIDTH = 416
DETAIL_POPUP_WIDTH = 404


def _show_layout_widgets(layout):
    """Deeply polish, show, and activate every widget & nested widget layout (e.g. inside GlassCard) before measuring."""
    for i in range(layout.count()):
        it = layout.itemAt(i)
        if it is None:
            continue
        w = it.widget()
        if w is not None:
            w.ensurePolished()
            child_lay = w.layout()
            if child_lay is not None:
                _show_layout_widgets(child_lay)
                child_lay.invalidate()
                child_lay.activate()
            if w.isHidden():
                w.show()
        elif it.layout() is not None:
            sub = it.layout()
            _show_layout_widgets(sub)
            sub.invalidate()
            sub.activate()


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            _clear_layout(item.layout())


def _screen_rect_for(widget):
    screen = QApplication.screenAt(widget.pos()) or QApplication.primaryScreen()
    return screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)


def _default_overlay_pos(sr: QRect) -> tuple[int, int]:
    """Place overlay near top-right leaving room on its right for DetailPopup so expanding never covers the board."""
    x = max(sr.left() + 12, sr.right() - OVERLAY_RICH_WIDTH - DETAIL_POPUP_WIDTH - 24)
    y = sr.top() + max(56, min(88, round(sr.height() * 0.055)))
    return x, y


def _mini_btn(text, callback, active=False, tooltip=None):
    btn = QPushButton(text)
    btn.setProperty("variant", "mini")
    btn.setProperty("active", "true" if active else "false")
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if tooltip:
        btn.setToolTip(tooltip)
    btn.clicked.connect(callback)
    return btn


class _ToggleableItemIcon(QLabel):
    """Clickable 24x24 core item icon supporting 1-click manual owned/unowned correction."""

    def __init__(self, pixmap, item_id, owned=False, on_toggle=None, tooltip="", parent=None):
        super().__init__(parent)
        self._item_id = item_id
        self._on_toggle = on_toggle
        self.setFixedSize(24, 24)
        self.setToolTip(tooltip)
        if on_toggle and item_id:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        if owned and pixmap is not None:
            marked = QPixmap(pixmap)
            p = QPainter(marked)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.fillRect(0, 0, marked.width(), marked.height(), QColor(6, 12, 16, 125))
            p.setBrush(QColor(46, 184, 122, 235))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(marked.width() - 12, marked.height() - 12, 11, 11)
            p.setPen(QColor(255, 255, 255))
            f = QFont("Microsoft YaHei UI", 7)
            f.setBold(True)
            p.setFont(f)
            p.drawText(QRect(marked.width() - 12, marked.height() - 12, 11, 11), Qt.AlignmentFlag.AlignCenter, "✓")
            p.end()
            self.setPixmap(marked)
        elif pixmap is not None:
            self.setPixmap(pixmap)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._on_toggle and self._item_id:
            self._on_toggle(self._item_id)
            event.accept()
            return
        super().mousePressEvent(event)


class _BoughtUnitChip(QFrame):
    """Stage 1 bench-tracked champion chip: left-click +1, right-click -1 (for sold cards)."""

    def __init__(self, unit_id, name, count, pixmap, on_adjust=None, parent=None):
        super().__init__(parent)
        self._unit_id = unit_id
        self._on_adjust = on_adjust
        self.setStyleSheet(
            "QFrame { background: rgba(229, 197, 122, 0.12); border: 1px solid rgba(229, 197, 122, 0.38); "
            "border-radius: 6px; }"
        )
        if on_adjust:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"{name} ×{count}（左键 +1 · 右键 -1 纠偏卖牌）")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 1, 5, 1)
        lay.setSpacing(3)
        if pixmap:
            ic = QLabel()
            ic.setPixmap(pixmap)
            ic.setFixedSize(16, 16)
            ic.setStyleSheet("border: none; background: transparent;")
            lay.addWidget(ic)
        lbl = QLabel(f"{name}×{count}" if not pixmap else f"×{count}")
        lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10px; font-weight: 700; border: none; background: transparent;")
        lay.addWidget(lbl)

    def mousePressEvent(self, event):
        if self._on_adjust and self._unit_id:
            if event.button() == Qt.MouseButton.RightButton:
                self._on_adjust(self._unit_id, -1)
                event.accept()
                return
            if event.button() == Qt.MouseButton.LeftButton:
                self._on_adjust(self._unit_id, 1)
                event.accept()
                return
        super().mousePressEvent(event)


class QtDetailPopup(QWidget):
    """Frosted-glass non-activating detail popup with 4x7 hex board, early transition & team code."""

    def __init__(self, icon_cache, *, on_enter=None, on_leave=None, on_toggle_pin=None,
                 on_lock_comp=None, on_pick_augment=None, on_exclude_comp=None,
                 on_copy_code=None, on_toggle_owned_item=None, opacity=0.94):
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.icon_cache = icon_cache
        self.on_enter = on_enter
        self.on_leave = on_leave
        self.on_toggle_pin = on_toggle_pin
        self.on_lock_comp = on_lock_comp
        self.on_pick_augment = on_pick_augment
        self.on_exclude_comp = on_exclude_comp
        self.on_copy_code = on_copy_code
        self.on_toggle_owned_item = on_toggle_owned_item
        self.pinned = False
        self.visible = False
        self.current_key = None
        self._board_tab_override = {}
        self._last_render_args = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.shell = GlassSurface(self, radius=14, alpha=250, border_alpha=155)
        outer.addWidget(self.shell)
        shell_lay = QVBoxLayout(self.shell)
        shell_lay.setContentsMargins(2, 4, 2, 4)
        shell_lay.setSpacing(0)

        self._scroll = QScrollArea(self.shell)
        self._scroll.setObjectName("detailPopupScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet("QScrollArea#detailPopupScroll { background: transparent; border: none; }")
        self._scroll.viewport().setAutoFillBackground(False)
        self._content = QWidget()
        self._content.setObjectName("detailPopupContent")
        self._content.setAutoFillBackground(False)
        self._content.setStyleSheet("#detailPopupContent { background: transparent; }")
        self.body_layout = QVBoxLayout(self._content)
        self.body_layout.setContentsMargins(10, 6, 10, 7)
        self.body_layout.setSpacing(7)
        self._scroll.setWidget(self._content)
        shell_lay.addWidget(self._scroll)

        self.setFixedWidth(DETAIL_POPUP_WIDTH)
        self.setWindowOpacity(opacity)
        self._handle, self.excluded_from_capture = configure_overlay_win32(self)

    def enterEvent(self, event):
        if self.on_enter:
            self.on_enter()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self.on_leave:
            self.on_leave()
        super().leaveEvent(event)

    def _switch_board_tab(self, comp_id, tab):
        self._board_tab_override[comp_id] = tab
        if self._last_render_args:
            anchor, overlay_win, detail, catalog, pinned = self._last_render_args
            self.current_key = None
            self.show_for(anchor, overlay_win, detail, catalog, pinned=pinned)

    def _copy_code_clicked(self, code, name, btn):
        if self.on_copy_code:
            self.on_copy_code(code, name)
        else:
            QApplication.clipboard().setText(code)
        btn.setText("✓ 已复制")
        QTimer.singleShot(1400, lambda b=btn: b.setText("复制码") if b and not b.isHidden() else None)

    def _render_early_board(self, parent_layout, early_board, phase="early"):
        is_mid = (phase == "mid") and bool(early_board.get("mid_cells") or early_board.get("mid_units"))
        phase_title = "6级中期过渡（3 阶段）" if is_mid else "4级前期过渡（2 阶段）"
        src_hint = early_board.get("source_label") or ""
        lbl = QLabel(f"{phase_title} · {src_hint}" if src_hint else phase_title)
        lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
        parent_layout.addWidget(lbl)

        card = GlassCard(radius=10, clickable=False)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(9, 8, 9, 8)
        cl.setSpacing(6)

        cells = early_board.get("mid_cells" if is_mid else "early_cells") or []
        units = early_board.get("mid_units" if is_mid else "early_units") or []
        if cells:
            cl.addWidget(HexBoardWidget(cells, self.icon_cache, height=136))
        elif units:
            prow = QHBoxLayout()
            prow.setSpacing(6)
            for u in units[:6]:
                prow.addWidget(ChampionPortrait(
                    u, self.icon_cache, size=36,
                    is_star=(u.get("stars") == 3), show_name=True,
                ))
            prow.addStretch(1)
            cl.addLayout(prow)

        traits = early_board.get("mid_traits" if is_mid else "early_traits") or []
        if traits:
            trow = QHBoxLayout()
            trow.setSpacing(5)
            tl = QLabel("激活羁绊")
            tl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            trow.addWidget(tl)
            for tr in traits[:4]:
                trow.addWidget(pill_badge(tr))
            trow.addStretch(1)
            cl.addLayout(trow)

        transfers = early_board.get("holder_transfers") or []
        if transfers:
            for tr in transfers[:2]:
                hrow = QHBoxLayout()
                hrow.setSpacing(5)
                hl = QLabel("装 · " + tr["text"])
                hl.setWordWrap(True)
                hl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10.5px; font-weight: 700;")
                hrow.addWidget(hl, 1)
                for it in (tr.get("items") or [])[:3]:
                    pix = self.icon_cache.get(it["id"], 20, item=True, radius=4)
                    if pix:
                        ic = QLabel()
                        ic.setPixmap(pix)
                        ic.setFixedSize(20, 20)
                        ic.setToolTip(it["name"])
                        hrow.addWidget(ic)
                cl.addLayout(hrow)
        else:
            for h in (early_board.get("item_holders") or [])[:2]:
                hrow = QHBoxLayout()
                hrow.setSpacing(6)
                hl = QLabel(f"打工 · {h['name']}")
                hl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
                hrow.addWidget(hl)
                for it in h["items"][:3]:
                    pix = self.icon_cache.get(it["id"], 20, item=True, radius=4)
                    if pix:
                        ic = QLabel()
                        ic.setPixmap(pix)
                        ic.setFixedSize(20, 20)
                        ic.setToolTip(it["name"])
                        hrow.addWidget(ic)
                hrow.addStretch(1)
                cl.addLayout(hrow)

        stage_tip = early_board.get("stage3_tip" if is_mid else "stage2_tip") or ""
        if stage_tip:
            st = QLabel(("3阶段：" if is_mid else "2阶段：") + stage_tip)
            st.setWordWrap(True)
            st.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 10px;")
            cl.addWidget(st)

        flex_units = early_board.get("flex_units") or []
        if flex_units:
            fl = QLabel("高人口补强：" + " · ".join(u["name"] for u in flex_units[:5]))
            fl.setWordWrap(True)
            fl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            cl.addWidget(fl)

        parent_layout.addWidget(card)

    def _render_comp(self, detail):
        # Header Row
        top = QHBoxLayout()
        top.setSpacing(5)
        title = QLabel(detail["name"])
        title.setFont(qfont(10, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(title, 1)
        if detail.get("team_code"):
            copy_btn = _mini_btn("复制码", lambda: None, tooltip="复制游戏内小队规划器阵容码 (Ctrl+V 导入)")
            copy_btn.clicked.connect(
                lambda _=False, c=detail["team_code"], n=detail["name"], b=copy_btn: self._copy_code_clicked(c, n, b)
            )
            top.addWidget(copy_btn)
        if self.on_lock_comp and detail.get("comp_id"):
            locked = bool(detail.get("is_target"))
            top.addWidget(_mini_btn(
                "★ 已锁阵" if locked else "锁阵",
                lambda _=False, cid=detail["comp_id"], l=locked: self.on_lock_comp(None if l else cid),
                active=locked,
            ))
        if self.on_exclude_comp and detail.get("comp_id") and not detail.get("is_target"):
            top.addWidget(_mini_btn(
                "避同行",
                lambda _=False, cid=detail["comp_id"]: self.on_exclude_comp(cid),
                tooltip="标记同行卷死，排除该阵容并重排最优转阵",
            ))
        if self.on_toggle_pin:
            top.addWidget(_mini_btn("收起固定" if self.pinned else "固定详情", self.on_toggle_pin, active=self.pinned))
        self.body_layout.addLayout(top)

        sub_row = QHBoxLayout()
        sub_row.setSpacing(6)
        if detail.get("metrics_line"):
            m = QLabel(detail["metrics_line"])
            m.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
            sub_row.addWidget(m, 1)
        if detail.get("pace_badge"):
            sub_row.addWidget(pill_badge(detail["pace_badge"]))
        if sub_row.count():
            self.body_layout.addLayout(sub_row)

        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet("background-color: rgba(229, 197, 122, 0.22);")
        self.body_layout.addWidget(sep)

        special = detail.get("special_condition")
        if special:
            warn = QLabel("⚠ " + special["label"])
            warn.setWordWrap(True)
            warn.setStyleSheet(
                f"background-color: {WARN_BG}; color: {WARN_HEX}; "
                "border: 1px solid rgba(244, 184, 96, 0.40); border-radius: 8px; "
                "padding: 5px 8px; font-size: 11px; font-weight: 700;"
            )
            self.body_layout.addWidget(warn)

        craftable = detail.get("craftable_now") or []
        slams = detail.get("flexible_slams") or []
        carousel = detail.get("carousel_components") or []
        reforge = detail.get("reforge_line")
        if craftable or slams or carousel or reforge:
            box = GlassCard(radius=9, clickable=False)
            bl = QVBoxLayout(box)
            bl.setContentsMargins(9, 6, 9, 6)
            bl.setSpacing(3)
            if craftable:
                lbl = QLabel("◆ 可立刻合：" + " / ".join(f"{c['name']}({c['recipe']})" for c in craftable[:2]))
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11px; font-weight: 700;")
                bl.addWidget(lbl)
            if slams:
                s0 = slams[0]
                samples = "、".join(s0["sample_comps"][:2])
                lbl = QLabel(f"万能抢血装：{s0['name']}({s0['recipe']}) · 通用{s0['comp_count']}套阵（{samples}等）")
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 10px; font-weight: 600;")
                bl.addWidget(lbl)
            if carousel:
                c_lbl = detail.get("carousel_label") or "选秀抢"
                lbl = QLabel(f"{c_lbl}：" + " · ".join(c["name"] for c in carousel[:3]))
                lbl.setWordWrap(True)
                lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
                bl.addWidget(lbl)
            if reforge:
                rf = QLabel("↻ " + reforge)
                rf.setWordWrap(True)
                rf.setStyleSheet("color: #5CC8FF; font-size: 10.5px; font-weight: 700;")
                bl.addWidget(rf)
            self.body_layout.addWidget(box)

        # Board view: 4-Lv Early / 6-Lv Mid / Final 4x7 Hex Board 3-tab switcher!
        mini_board = detail.get("mini_board")
        early_board = detail.get("early_board")
        comp_id = detail.get("comp_id")
        has_final = bool(mini_board and mini_board.get("cells"))
        has_early = bool(early_board and (early_board.get("early_cells") or early_board.get("early_units")))
        has_mid = bool(early_board and (early_board.get("mid_cells") or early_board.get("mid_units")))

        tab_opts = {}
        if has_early:
            tab_opts["early"] = "4级前期"
        if has_mid:
            tab_opts["mid"] = "6级中期"
        if has_final:
            tab_opts["final"] = "最终大成"

        active_tab = self._board_tab_override.get(comp_id, detail.get("default_board_tab", "final"))
        if active_tab not in tab_opts:
            active_tab = "final" if "final" in tab_opts else (next(iter(tab_opts), "final"))

        if len(tab_opts) >= 2:
            tab_row = QHBoxLayout()
            sw = SegmentedSwitch(tab_opts, active_tab)
            sw.changed.connect(lambda t, cid=comp_id: self._switch_board_tab(cid, t))
            tab_row.addWidget(sw)
            tab_row.addStretch(1)
            self.body_layout.addLayout(tab_row)

        if active_tab in ("early", "mid") and early_board:
            self._render_early_board(self.body_layout, early_board, phase=active_tab)
        elif has_final:
            lbl = QLabel(mini_board.get("source_label", "站位示例 · 上方朝向敌方"))
            lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(lbl)
            self.body_layout.addWidget(HexBoardWidget(mini_board["cells"], self.icon_cache, height=150))

        # Core Gear (compact 3-icon rows + alternative substitutes; click icon to toggle owned/unowned)
        gear = detail.get("gear") or []
        if gear:
            lbl = QLabel("核心三神装（含平替 · 点击图标标已有/未有）" if self.on_toggle_owned_item else "核心三神装（含平替）")
            lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(lbl)
            gear_row = QHBoxLayout()
            gear_row.setSpacing(6)
            for group in gear[:2]:
                card = GlassCard(radius=9, clickable=False)
                cv = QVBoxLayout(card)
                cv.setContentsMargins(8, 6, 8, 6)
                cv.setSpacing(4)
                cl = QHBoxLayout()
                cl.setSpacing(4)
                h = QLabel(f"{group['role']} · {group['unit_name']}")
                h.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if group['role'] == '主C' else FG_HEX}; font-size: 11px; font-weight: 700;")
                cl.addWidget(h)
                cl.addStretch(1)
                alts = group.get("alternatives") or []
                for item in group.get("items", [])[:3]:
                    pix = self.icon_cache.get(item.get("id"), 24, item=True, radius=5)
                    if pix:
                        recipe = item.get("recipe")
                        core_note = item.get("core_note")
                        is_owned_it = bool(item.get("owned"))
                        slot_alts = [
                            (a["name"] + "(次选)" if a.get("degraded") else a["name"])
                            for a in alts[:3] if a.get("replaces_id") == item.get("id")
                        ]
                        alt_tip = ("\n可平替：" + " / ".join(slot_alts)) if slot_alts else ""
                        note_tip = f"\n{core_note}" if core_note else ""
                        status_tip = "\n状态：✓ 已有（点击取消标记）" if is_owned_it else "\n点击手动标记「已有」以扣除选秀缺口"
                        tip = item["name"] + (f"\n合成：{recipe}" if recipe else "") + note_tip + alt_tip + (
                            status_tip if self.on_toggle_owned_item else ""
                        )
                        ic = _ToggleableItemIcon(
                            pix, item.get("id"), owned=is_owned_it,
                            on_toggle=self.on_toggle_owned_item, tooltip=tip,
                        )
                        cl.addWidget(ic)
                cv.addLayout(cl)
                if alts:
                    ar = QHBoxLayout()
                    ar.setSpacing(4)
                    al = QLabel("平替")
                    al.setStyleSheet(f"color: {MUTED_HEX}; font-size: 9.5px;")
                    ar.addWidget(al)
                    ar.addStretch(1)
                    for alt in alts[:3]:
                        pix = self.icon_cache.get(alt.get("id"), 16, item=True, radius=4)
                        if not pix:
                            continue
                        rep_id = alt.get("replaces_id")
                        rep_name = alt.get("replaces_name") or ""
                        role_hint = alt.get("role_hint") or ""
                        recipe = alt.get("recipe") or ""
                        prefix_lbl = "降级次选" if alt.get("degraded") else "平替"
                        tip = (
                            f"{prefix_lbl} · 缺「{rep_name}」→ 换「{alt['name']}」"
                            + (f"（{role_hint}）" if role_hint else "")
                            if rep_name else f"平替 · {alt['name']}"
                        ) + (f"\n合成：{recipe}" if recipe else "")
                        rep_pix = self.icon_cache.get(rep_id, 14, item=True, radius=3) if rep_id else None
                        if rep_pix:
                            pair = QFrame()
                            pair.setStyleSheet(
                                "QFrame { background: rgba(255,255,255,0.045); "
                                "border: 1px solid rgba(229,197,122,0.22); border-radius: 5px; }"
                            )
                            pair.setToolTip(tip)
                            pl = QHBoxLayout(pair)
                            pl.setContentsMargins(2, 1, 2, 1)
                            pl.setSpacing(2)
                            ri = QLabel()
                            ri.setPixmap(rep_pix)
                            ri.setFixedSize(14, 14)
                            ri.setStyleSheet("border: none; background: transparent;")
                            pl.addWidget(ri)
                            arr = QLabel("→")
                            arr.setStyleSheet(f"color: {GOLD_HEX}; font-size: 9px; font-weight: 700; border: none; background: transparent;")
                            pl.addWidget(arr)
                            ai = QLabel()
                            ai.setPixmap(pix)
                            ai.setFixedSize(16, 16)
                            ai.setStyleSheet("border: none; background: transparent;")
                            pl.addWidget(ai)
                            ar.addWidget(pair)
                        else:
                            ic = QLabel()
                            ic.setPixmap(pix)
                            ic.setFixedSize(18, 18)
                            ic.setToolTip(tip)
                            ar.addWidget(ic)
                    cv.addLayout(ar)
                gear_row.addWidget(card, 1)
            self.body_layout.addLayout(gear_row)

        # Overflow Gear (副C / 副坦 when extra items are available)
        overflow = detail.get("overflow_gear") or []
        if overflow:
            olbl = QLabel("装备富余 · 养副C / 副坦")
            olbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10.5px; font-weight: 700;")
            self.body_layout.addWidget(olbl)
            orow = QHBoxLayout()
            orow.setSpacing(6)
            for group in overflow[:2]:
                card = GlassCard(radius=9, clickable=False)
                cl = QHBoxLayout(card)
                cl.setContentsMargins(8, 5, 8, 5)
                cl.setSpacing(5)
                h = QLabel(f"{group['role']} · {group['unit_name']}")
                h.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 10.5px; font-weight: 700;")
                cl.addWidget(h)
                cl.addStretch(1)
                for item in group.get("items", [])[:3]:
                    pix = self.icon_cache.get(item.get("id"), 22, item=True, radius=5)
                    if pix:
                        ic = QLabel()
                        ic.setPixmap(pix)
                        ic.setFixedSize(22, 22)
                        recipe = item.get("recipe")
                        ic.setToolTip(item["name"] + (f"\n合成：{recipe}" if recipe else ""))
                        cl.addWidget(ic)
                orow.addWidget(card, 1)
            self.body_layout.addLayout(orow)

        # Prominent Gold-Framed Unlockable Champion Callout (below Equipment, above Tempo Plan)
        unlock_hints = detail.get("unlock_hints") or []
        if unlock_hints:
            has_key = any(uh.get("is_key") or uh.get("urgent") for uh in unlock_hints)
            ulbl = QLabel(
                f"★ 关键解锁条件（共 {len(unlock_hints)} 名）"
                if has_key else f"◆ 解锁弈子提示（共 {len(unlock_hints)} 名）"
            )
            ulbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(ulbl)
            ucard = GlassCard(radius=9, clickable=False, tone="gold")
            ul = QVBoxLayout(ucard)
            ul.setContentsMargins(9, 7, 9, 7)
            ul.setSpacing(6)
            for uh in unlock_hints[:5]:
                urow = QHBoxLayout()
                urow.setSpacing(7)
                pix = self.icon_cache.get(uh.get("id"), 26, radius=6)
                if pix:
                    ic = QLabel()
                    ic.setPixmap(pix)
                    ic.setFixedSize(26, 26)
                    ic.setStyleSheet("border: 1.5px solid rgba(245, 220, 155, 0.85); border-radius: 6px;")
                    urow.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
                txt_col = QVBoxLayout()
                txt_col.setContentsMargins(0, 0, 0, 0)
                txt_col.setSpacing(2)
                role_tag = "主C · " if uh.get("is_carry") else (f"{uh['cost']}费核心 · " if uh.get("cost", 0) >= 4 else "")
                head = QLabel(f"<b>{uh['name']}</b>（{role_tag}{uh['badge']}）：{uh['condition']}")
                head.setWordWrap(True)
                head.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if (uh.get('is_key') or uh.get('urgent')) else FG_HEX}; font-size: 10.5px;")
                txt_col.addWidget(head)
                if uh.get("caution"):
                    caut = QLabel("⚠ " + uh["caution"])
                    caut.setWordWrap(True)
                    caut.setStyleSheet(f"color: {WARN_HEX}; font-size: 10px; font-weight: 700;")
                    txt_col.addWidget(caut)
                urow.addLayout(txt_col, 1)
                ul.addLayout(urow)
            self.body_layout.addWidget(ucard)

        # Round-exact Tempo Plan (Leveling + Rolling + 2-1~2-3 Seraphine unlock reminder)
        tempo = detail.get("tempo_plan") or {}
        if tempo:
            tmplbl = QLabel("运营要点")
            tmplbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(tmplbl)
            tmpcard = GlassCard(radius=9, clickable=False)
            tml = QVBoxLayout(tmpcard)
            tml.setContentsMargins(9, 7, 9, 7)
            tml.setSpacing(4)
            if tempo.get("seraphine_alert"):
                sa = QLabel(tempo["seraphine_alert"])
                sa.setWordWrap(True)
                sa.setStyleSheet(
                    f"background: {WARN_BG}; color: {GOLD_BRIGHT_HEX}; border: 1px solid rgba(244,184,96,0.45); "
                    "border-radius: 6px; padding: 4px 6px; font-size: 10.5px; font-weight: 700;"
                )
                tml.addWidget(sa)
            elif tempo.get("seraphine_note"):
                sn = QLabel("★ 萨勒芬妮：" + tempo["seraphine_note"])
                sn.setWordWrap(True)
                sn.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10.5px; font-weight: 700;")
                tml.addWidget(sn)
            for prefix, key in (("升人口：", "level_line"), ("D牌：", "roll_line")):
                if tempo.get(key):
                    row = QLabel(prefix + tempo[key])
                    row.setWordWrap(True)
                    row.setStyleSheet(f"color: {FG_HEX}; font-size: 10.5px;")
                    tml.addWidget(row)
            late_cap = detail.get("late_cap") or {}
            for key in ("cap_line", "emblem_line", "flex_swap_line"):
                if late_cap.get(key):
                    row = QLabel(late_cap[key])
                    row.setWordWrap(True)
                    if key == "flex_swap_line":
                        row.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10px; font-weight: 600;")
                    else:
                        row.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 10px;")
                    tml.addWidget(row)
            self.body_layout.addWidget(tmpcard)

        # S19 In-Game Tactical Details (Illbeats, Mundo contract, Heartsteel bias, etc.)
        tactical_tips = detail.get("tactical_tips") or []
        if tactical_tips:
            tlbl = QLabel("局内细节")
            tlbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(tlbl)
            tcard = GlassCard(radius=9, clickable=False)
            tl = QVBoxLayout(tcard)
            tl.setContentsMargins(9, 7, 9, 7)
            tl.setSpacing(4)
            for tip in tactical_tips[:3]:
                trow = QLabel("▸ " + tip)
                trow.setWordWrap(True)
                trow.setStyleSheet(f"color: {FG_HEX}; font-size: 10.5px;")
                tl.addWidget(trow)
            self.body_layout.addWidget(tcard)

        # Full core roster portraits (up to 10 in 2 rows of 5)
        units = detail.get("units") or []
        targets = set(detail.get("three_star_ids") or [])
        if units:
            lbl = QLabel("完整阵容" + ("  （金标追三）" if targets else ""))
            lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
            self.body_layout.addWidget(lbl)
            grid = QGridLayout()
            grid.setHorizontalSpacing(6)
            grid.setVerticalSpacing(4)
            for idx, unit in enumerate(units[:10]):
                r, c = divmod(idx, 5)
                grid.addWidget(
                    ChampionPortrait(unit, self.icon_cache, size=34, is_star=unit["id"] in targets, show_name=True),
                    r, c, Qt.AlignmentFlag.AlignCenter,
                )
            self.body_layout.addLayout(grid)

        if detail.get("pacing_hint") and detail["pacing_hint"] != (detail.get("tempo_plan") or {}).get("seraphine_alert"):
            p = QLabel("节奏：" + detail["pacing_hint"])
            p.setWordWrap(True)
            p.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px;")
            self.body_layout.addWidget(p)

        for reason in (detail.get("reasons") or [])[:2]:
            color = SUCCESS_HEX if reason.startswith(("成装", "已上场", "商店", "已选")) else FG_SOFT_HEX
            r = QLabel("• " + reason)
            r.setWordWrap(True)
            r.setStyleSheet(f"color: {color}; font-size: 11px;")
            self.body_layout.addWidget(r)

        if detail.get("guide_summary"):
            g = QLabel(detail["guide_summary"])
            g.setWordWrap(True)
            g.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            self.body_layout.addWidget(g)

    def _render_augment(self, detail):
        top = QHBoxLayout()
        top.setSpacing(6)
        title = QLabel(detail["name"])
        title.setFont(qfont(11, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(title, 1)
        if self.on_pick_augment and detail.get("augment_id"):
            owned = bool(detail.get("is_owned"))
            top.addWidget(_mini_btn(
                "✓ 已记录" if owned else "我选了这个",
                lambda _=False, aid=detail["augment_id"], ucid=detail.get("unlocks_comp_id"): self.on_pick_augment(aid, ucid),
                active=owned,
            ))
        if self.on_toggle_pin:
            top.addWidget(_mini_btn("收起固定" if self.pinned else "固定详情", self.on_toggle_pin, active=self.pinned))
        self.body_layout.addLayout(top)

        if detail.get("unlocks_text"):
            warn = QLabel(detail["unlocks_text"])
            warn.setWordWrap(True)
            warn.setStyleSheet(
                f"background-color: {WARN_BG}; color: {WARN_HEX}; "
                "border: 1px solid rgba(244, 184, 96, 0.40); border-radius: 8px; "
                "padding: 5px 8px; font-size: 11px; font-weight: 700;"
            )
            self.body_layout.addWidget(warn)
        for reason in (detail.get("reasons") or [])[:4]:
            r = QLabel("• " + reason)
            r.setWordWrap(True)
            r.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
            self.body_layout.addWidget(r)

    def show_for(self, anchor_widget, overlay_window, detail, catalog=None, pinned=False):
        if not detail:
            return
        self._last_render_args = (anchor_widget, overlay_window, detail, catalog, pinned)
        self.icon_cache.sync(catalog)
        self.pinned = pinned
        comp_tab = self._board_tab_override.get(detail.get("comp_id"))
        render_key = (detail.get("key"), pinned, comp_tab)
        needs_rebuild = (render_key != self.current_key)
        if needs_rebuild:
            self.setUpdatesEnabled(False)
        try:
            if needs_rebuild:
                self.current_key = render_key
                _clear_layout(self.body_layout)
                if detail.get("kind") == "augment":
                    self._render_augment(detail)
                else:
                    self._render_comp(detail)
                _show_layout_widgets(self.body_layout)
                self._scroll.verticalScrollBar().setValue(0)

            sr = _screen_rect_for(overlay_window)
            pw = self.width()
            # Activate content layout synchronously so dynamic in-place refreshes never read a stale/clipped sizeHint.
            self._content.setFixedWidth(pw - 26)
            if self._content.layout():
                self._content.layout().invalidate()
                self._content.layout().activate()
            self._content.adjustSize()
            content_h = max(
                self._content.sizeHint().height(),
                self._content.minimumSizeHint().height(),
                self._content.height(),
            ) + 16
            ph = min(sr.height() - 24, max(120, content_h))
            if self.height() != ph or self.width() != pw:
                self.resize(pw, ph)

            ox, oy, ow = overlay_window.x(), overlay_window.y(), overlay_window.width()
            # Always prefer opening to the RIGHT of the overlay so expanding never covers the center chessboard.
            if ox + ow + 10 + pw <= sr.right() - 8:
                x = ox + ow + 10
            elif ox - pw - 10 >= sr.left() + 8:
                x = ox - pw - 10
            else:
                x = max(sr.left() + 8, min(ox + ow + 10, sr.right() - pw - 8))
            if not pinned and anchor_widget is not None:
                try:
                    ay = anchor_widget.mapToGlobal(QPoint(0, 0)).y()
                except RuntimeError:
                    ay = oy
            else:
                ay = oy
            y = max(sr.top() + 8, min(ay, sr.bottom() - ph - 8))
            if self.x() != x or self.y() != y:
                self.move(x, y)
        finally:
            if needs_rebuild:
                self.setUpdatesEnabled(True)
        shown = show_overlay_noactivate(self)
        self.visible = bool(shown and self.isVisible())

    def hide_popup(self):
        if self.visible or self.isVisible():
            self.hide()
        self.visible = bool(self.isVisible())


class QtAdviceOverlay(QWidget):
    """Scheme B Frosted Obsidian Glass in-game overlay (non-activating, capture-excluded)."""

    def __init__(self, on_close, *, on_lock_comp=None, on_pick_augment=None,
                 on_toggle_list=None, on_exclude_comp=None, on_clear_excluded=None,
                 on_copy_code=None, on_open_s19_tools=None,
                 on_exit_augment=None, on_reset_initial=None, on_refresh=None,
                 on_toggle_owned_item=None, on_adjust_stage1_bought=None,
                 on_switch_auto_augment=None, on_dismiss_pending_aug=None,
                 on_add_augment=None, on_toggle_unit_star=None):
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWindowTitle(ui_text("云顶即时建议"))

        self.on_close = on_close
        self.on_lock_comp = on_lock_comp
        self.on_pick_augment = on_pick_augment
        self.on_toggle_list = on_toggle_list
        self.on_exclude_comp = on_exclude_comp
        self.on_clear_excluded = on_clear_excluded
        self.on_copy_code = on_copy_code
        self.on_open_s19_tools = on_open_s19_tools
        self.on_exit_augment = on_exit_augment
        self.on_reset_initial = on_reset_initial
        self.on_refresh = on_refresh
        self.on_toggle_unit_star = on_toggle_unit_star
        self.on_toggle_owned_item = on_toggle_owned_item
        self.on_adjust_stage1_bought = on_adjust_stage1_bought
        self.on_switch_auto_augment = on_switch_auto_augment
        self.on_dismiss_pending_aug = on_dismiss_pending_aug
        self.on_add_augment = on_add_augment

        self.prefs = load_overlay_prefs()
        self.opacity = self.prefs["opacity"]
        self.collapsed = self.prefs["collapsed"]
        self.detail_pinned = False
        self.visible = False
        self.text = None
        self.structured_mode = False
        self.structured_signature = None
        self._catalog = None
        self._last_payload = None
        self._default_detail = None
        self._active_detail = None
        self._hovered_card = None
        self._drag_offset = None

        self.icon_cache = QtIconCache()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.shell = GlassSurface(self, radius=14, alpha=246, border_alpha=145)
        outer.addWidget(self.shell)

        self.shell_layout = QVBoxLayout(self.shell)
        self.shell_layout.setContentsMargins(10, 8, 10, 9)
        self.shell_layout.setSpacing(6)
        self.shell_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.header_widget = QWidget()
        header = QHBoxLayout(self.header_widget)
        header.setContentsMargins(2, 0, 0, 0)
        header.setSpacing(4)
        brand_pix = brand_pixmap(18)
        if brand_pix:
            ic_lbl = QLabel()
            ic_lbl.setPixmap(brand_pix)
            ic_lbl.setFixedSize(18, 18)
            header.addWidget(ic_lbl)
        self.brand_label = QLabel("TDE" if brand_pix else "◆ TDE")
        self.brand_label.setFont(qfont(10, True))
        self.brand_label.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        header.addWidget(self.brand_label)

        self.hud_label = QLabel("")
        self.hud_label.setFont(qfont(9, True))
        self.hud_label.setStyleSheet(f"color: {FG_HEX};")
        header.addWidget(self.hud_label, 1)

        if self.on_refresh:
            self.refresh_btn = _mini_btn(
                "↻ 刷新",
                self.on_refresh,
                active=True,
                tooltip="立即扫描当前盘面、爆出的棋子/装备与商店（不切出游戏）",
            )
            header.addWidget(self.refresh_btn)
        else:
            self.refresh_btn = None
        if self.on_open_s19_tools:
            self.s19_btn = _mini_btn(
                "机制",
                self.on_open_s19_tools,
                tooltip="打开 S19 机制工具箱（史密奇 9 羁绊计算 / 琴女合奏速查 / 全 32 解锁表）",
            )
            header.addWidget(self.s19_btn)
        self.pin_btn = _mini_btn("固定详情", self.toggle_detail_pin, active=False)
        header.addWidget(self.pin_btn)
        self._reset_confirm_armed = False
        self._reset_confirm_timer = QTimer(self)
        self._reset_confirm_timer.setSingleShot(True)
        self._reset_confirm_timer.timeout.connect(self._disarm_reset_confirm)
        if self.on_reset_initial:
            self.reset_btn = _mini_btn(
                "重置",
                self._handle_reset_click,
                tooltip="回到初始状态：退出海克斯/锁阵并清空本局记录（对局中需连点两次防误触）",
            )
            header.addWidget(self.reset_btn)
        else:
            self.reset_btn = None
        self.collapse_btn = _mini_btn("▾" if self.collapsed else "—", self.toggle_collapsed)
        header.addWidget(self.collapse_btn)
        self.close_btn = _mini_btn("×", on_close)
        header.addWidget(self.close_btn)
        self.shell_layout.addWidget(self.header_widget)

        self.divider = QFrame()
        self.divider.setFixedHeight(1)
        self.divider.setStyleSheet("background-color: rgba(229, 197, 122, 0.20);")
        self.shell_layout.addWidget(self.divider)

        self.plain_label = QLabel("")
        self.plain_label.setWordWrap(True)
        self.plain_label.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; padding: 4px 2px;")
        self.shell_layout.addWidget(self.plain_label)

        self.structured_container = QWidget()
        self.structured_layout = QVBoxLayout(self.structured_container)
        self.structured_layout.setContentsMargins(0, 2, 0, 0)
        self.structured_layout.setSpacing(6)
        self.structured_container.hide()
        self.shell_layout.addWidget(self.structured_container)

        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(self._fire_hover_popup)
        self._pending_hover = None

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._check_hide_popup)

        self.detail_popup = QtDetailPopup(
            self.icon_cache,
            on_enter=self._hide_timer.stop,
            on_leave=self._schedule_hide_popup,
            on_toggle_pin=self.toggle_detail_pin,
            on_lock_comp=self._handle_lock_comp,
            on_pick_augment=self._handle_pick_augment,
            on_exclude_comp=self._handle_exclude_comp,
            on_copy_code=self.on_copy_code,
            on_toggle_owned_item=self.on_toggle_owned_item,
            opacity=self.opacity,
        )

        sr = _screen_rect_for(self)
        def_x, def_y = _default_overlay_pos(sr)
        raw_x = self.prefs.get("x")
        raw_y = self.prefs.get("y")
        init_x = def_x if raw_x is None else max(sr.left(), min(raw_x, sr.right() - OVERLAY_RICH_WIDTH - 12))
        init_y = def_y if raw_x is None or raw_y is None else max(sr.top(), min(raw_y, sr.bottom() - 120))
        self.setFixedWidth(OVERLAY_TEXT_WIDTH)
        self.move(init_x, init_y)
        self.setWindowOpacity(self.opacity)
        self._handle, self.excluded_from_capture = configure_overlay_win32(self)
        debug.record("overlay.ready", backend="PySide6", excluded_from_capture=self.excluded_from_capture, opacity=self.opacity)

    def _disarm_reset_confirm(self):
        self._reset_confirm_armed = False
        if self.reset_btn is not None:
            self.reset_btn.setText("重置")
            self.reset_btn.setStyleSheet(
                f"QPushButton {{ background: rgba(255, 255, 255, 0.06); color: {FG_SOFT_HEX}; "
                "border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 6px; padding: 2px 7px; font-size: 10px; font-weight: 700; }"
                f"QPushButton:hover {{ background: rgba(255, 255, 255, 0.14); color: {FG_HEX}; }}"
            )

    def _handle_reset_click(self):
        if not self.on_reset_initial:
            return
        payload = self._last_payload if isinstance(self._last_payload, dict) else {}
        active_match = bool(
            payload.get("has_target")
            or payload.get("mode") in ("locked", "augments", "artifacts")
            or payload.get("owned_augment_chips")
        )
        if active_match and not self._reset_confirm_armed:
            self._reset_confirm_armed = True
            if self.reset_btn is not None:
                self.reset_btn.setText("确认重置?")
                self.reset_btn.setStyleSheet(
                    "QPushButton { background: rgba(255, 92, 92, 0.28); color: #FFD0D0; "
                    "border: 1px solid rgba(255, 110, 110, 0.85); border-radius: 6px; padding: 2px 7px; font-size: 10px; font-weight: 700; }"
                    "QPushButton:hover { background: rgba(255, 92, 92, 0.42); color: #FFFFFF; }"
                )
            self._reset_confirm_timer.start(3000)
            return
        self._reset_confirm_timer.stop()
        self._disarm_reset_confirm()
        self.on_reset_initial()

    def _save_prefs(self):
        self.prefs["x"] = max(0, self.x())
        self.prefs["y"] = max(0, self.y())
        self.prefs["opacity"] = self.opacity
        self.prefs["collapsed"] = self.collapsed
        save_overlay_prefs(self.prefs)

    def reset_position(self):
        self.collapsed = False
        self.collapse_btn.setText("—")
        def_x, def_y = _default_overlay_pos(_screen_rect_for(self))
        self.move(def_x, def_y)
        self._apply_collapse_layout()
        self._save_prefs()
        if self.detail_pinned and self.detail_popup.visible and self._active_detail:
            self.detail_popup.show_for(None, self, self._active_detail, self._catalog, pinned=True)

    def set_opacity(self, opacity):
        self.opacity = round(min(1.0, max(0.65, float(opacity))), 2)
        self.setWindowOpacity(self.opacity)
        self.detail_popup.setWindowOpacity(self.opacity)
        self._save_prefs()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.header_widget.geometry().contains(event.position().toPoint()):
            if not self.detail_pinned:
                self._hide_popup_now()
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            pos = event.globalPosition().toPoint() - self._drag_offset
            self.move(max(0, pos.x()), max(0, pos.y()))
            if self.detail_pinned and self.detail_popup.visible and self._active_detail:
                self.detail_popup.show_for(None, self, self._active_detail, self._catalog, pinned=True)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None:
            self._drag_offset = None
            self._save_prefs()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.header_widget.geometry().contains(event.position().toPoint()):
            self.toggle_collapsed()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _handle_lock_comp(self, comp_id):
        if self.on_lock_comp:
            self.on_lock_comp(comp_id)

    def _handle_pick_augment(self, aug_id, unlocks_comp_id=None):
        if self.on_pick_augment:
            self.on_pick_augment(aug_id, unlocks_comp_id)

    def _handle_exclude_comp(self, comp_id):
        if self.on_exclude_comp:
            self.on_exclude_comp(comp_id)

    def _sync_pin_button(self):
        self.pin_btn.setText("收起详情" if self.detail_pinned else "固定详情")
        self.pin_btn.setProperty("active", "true" if self.detail_pinned else "false")
        self.pin_btn.style().unpolish(self.pin_btn)
        self.pin_btn.style().polish(self.pin_btn)

    def set_refreshing(self, busy: bool):
        if not self.refresh_btn:
            return
        self.refresh_btn.setEnabled(not busy)
        self.refresh_btn.setText("刷新中" if busy else "↻ 刷新")

    def toggle_detail_pin(self):
        self.detail_pinned = not self.detail_pinned
        self._sync_pin_button()
        self._hover_timer.stop()
        self._hide_timer.stop()
        if self.detail_pinned:
            detail = self._active_detail or self._default_detail
            if detail and self.visible:
                self._active_detail = detail
                self.detail_popup.show_for(None, self, detail, self._catalog, pinned=True)
        else:
            self.detail_popup.pinned = False
            self.detail_popup.hide_popup()

    def toggle_collapsed(self):
        self.collapsed = not self.collapsed
        self.collapse_btn.setText("▾" if self.collapsed else "—")
        self._save_prefs()
        self._apply_collapse_layout()

    def _ensure_fixed_width(self, width: int):
        if self.minimumWidth() != width or self.maximumWidth() != width:
            self.setFixedWidth(width)

    def _fit_height(self, *, allow_shrink: bool = True):
        """Resize the frameless overlay atomically to its exact settled height without upward collapse."""
        try:
            root_lay = self.layout()
            if self.collapsed:
                self.shell_layout.invalidate()
                self.shell_layout.activate()
                if root_lay is not None:
                    root_lay.invalidate()
                    root_lay.activate()
                hdr_h = self.header_widget.sizeHint().height() + 14
                target_w = max(300, min(480, root_lay.sizeHint().width() if root_lay is not None else 360))
                hint_h = max(34, min(hdr_h, root_lay.sizeHint().height() if root_lay is not None else hdr_h))
                if self.minimumHeight() != 0:
                    self.setMinimumHeight(0)
                if self.maximumHeight() != 16777215:
                    self.setMaximumHeight(16777215)
                if self.height() != hint_h or self.width() != target_w:
                    self.resize(target_w, hint_h)
                return

            target_w = OVERLAY_RICH_WIDTH if self.structured_mode else OVERLAY_TEXT_WIDTH
            body_w = max(200, target_w - 20)
            if self.structured_mode:
                if self.structured_container.minimumWidth() != body_w or self.structured_container.maximumWidth() != body_w:
                    self.structured_container.setFixedWidth(body_w)
                _show_layout_widgets(self.structured_layout)
            self.structured_layout.invalidate()
            self.structured_layout.activate()
            self.shell_layout.invalidate()
            self.shell_layout.activate()
            if root_lay is not None:
                root_lay.invalidate()
                root_lay.activate()
            if self.minimumHeight() != 0:
                self.setMinimumHeight(0)
            if self.maximumHeight() != 16777215:
                self.setMaximumHeight(16777215)

            hdr_h = max(26, self.header_widget.sizeHint().height())
            hfw = root_lay.totalHeightForWidth(target_w) if (root_lay is not None and root_lay.hasHeightForWidth()) else -1
            lay_h = root_lay.sizeHint().height() if root_lay is not None else 0
            hint_h = max(34, hfw, lay_h, self.sizeHint().height())

            if self.structured_mode and self.structured_layout.count() > 0:
                body_hfw = self.structured_layout.totalHeightForWidth(body_w) if self.structured_layout.hasHeightForWidth() else -1
                body_sh = self.structured_layout.sizeHint().height()
                body_h = max(body_hfw, body_sh)
                if body_h <= 10:
                    # Layout still settling: never collapse upward to header-only height.
                    return
                hint_h = max(hint_h, body_h + hdr_h + 26)

            if not allow_shrink and hint_h < self.height():
                hint_h = self.height()

            if self.height() != hint_h or self.width() != target_w:
                self.resize(target_w, hint_h)
        except RuntimeError:
            pass

    def _apply_collapse_layout(self):
        if self.collapsed:
            self.divider.hide()
            self.plain_label.hide()
            self.structured_container.hide()
            capsule = (self._last_payload or {}).get("collapsed_text") or (
                f"◆ {self.hud_label.text()}" if self.hud_label.text() else "◆ 云顶定阵"
            )
            self.brand_label.setText(capsule)
            self.hud_label.setText("")
            self.setMinimumWidth(300)
            self.setMaximumWidth(480)
            self._fit_height(allow_shrink=True)
        else:
            self.brand_label.setText("TDE" if brand_pixmap(18) else "◆ TDE")
            if self.divider.isHidden():
                self.divider.show()
            if self.structured_mode:
                self.hud_label.setText((self._last_payload or {}).get("hud_badge", ""))
                if not self.plain_label.isHidden():
                    self.plain_label.hide()
                if self.structured_container.isHidden():
                    self.structured_container.show()
                self._ensure_fixed_width(OVERLAY_RICH_WIDTH)
            else:
                self.hud_label.setText("")
                if not self.structured_container.isHidden():
                    self.structured_container.hide()
                if self.plain_label.isHidden():
                    self.plain_label.show()
                self._ensure_fixed_width(OVERLAY_TEXT_WIDTH)
            self._fit_height(allow_shrink=True)
            # Only grow (never shrink upward) if async font metrics add a few pixels on next tick.
            QTimer.singleShot(0, lambda: self._fit_height(allow_shrink=False))

    def _card_hover(self, card, detail, entered):
        if entered:
            self._hide_timer.stop()
            self._hovered_card = card
            self._active_detail = detail
            self._pending_hover = (card, detail)
            self._hover_timer.start(0 if (self.detail_popup.visible or self.detail_pinned) else 110)
        else:
            self._schedule_hide_popup()

    def _fire_hover_popup(self):
        if not self._pending_hover or not self.visible:
            return
        card, detail = self._pending_hover
        if not self.detail_pinned and self._hovered_card is not card:
            return
        try:
            # Verify the anchor card's underlying C++ QWidget is still alive after layout rebuilds.
            if card is not None:
                _ = card.isVisible()
        except RuntimeError:
            self._pending_hover = None
            self._hovered_card = None
            return
        self._active_detail = detail
        self.detail_popup.show_for(card, self, detail, self._catalog, pinned=self.detail_pinned)

    def _schedule_hide_popup(self):
        if not self.detail_pinned:
            self._hide_timer.start(190)

    def _check_hide_popup(self):
        if self.detail_pinned:
            return
        pos = QCursor.pos()
        if self.detail_popup.visible and self.detail_popup.frameGeometry().adjusted(-6, -6, 6, 6).contains(pos):
            return
        if self._hovered_card is not None:
            try:
                rect = QRect(self._hovered_card.mapToGlobal(QPoint(0, 0)), self._hovered_card.size())
                if rect.adjusted(-3, -3, 3, 3).contains(pos):
                    return
            except RuntimeError:
                pass
        self._hide_popup_now()

    def _hide_popup_now(self):
        self._hover_timer.stop()
        self._hide_timer.stop()
        self._hovered_card = None
        self.detail_popup.hide_popup()

    def _set_visible(self, show):
        if show != self.visible:
            if show:
                shown = show_overlay_noactivate(self)
                self.visible = bool(shown and self.isVisible())
                if self.visible and self.detail_pinned:
                    detail = self._active_detail or self._default_detail
                    if detail:
                        self.detail_popup.show_for(None, self, detail, self._catalog, pinned=True)
                if self.visible:
                    debug.record("overlay.shown")
                else:
                    debug.record("overlay.show_blocked", reason="capture_protection_or_visibility")
            else:
                self._hide_popup_now()
                self.hide()
                self.visible = bool(self.isVisible())
                debug.record("overlay.hidden")

    def update(self, text, show):
        self._last_payload = None
        self._default_detail = None
        self._active_detail = None
        self.structured_mode = False
        self.structured_signature = None
        if self.detail_pinned or self.detail_popup.visible:
            self.detail_pinned = False
            self.pin_btn.setText("固定详情")
            self.pin_btn.setProperty("active", "false")
            self.pin_btn.style().unpolish(self.pin_btn)
            self.pin_btn.style().polish(self.pin_btn)
            self._hide_popup_now()
        if text != self.text:
            self.text = text
            self.plain_label.setText(text)
            self._apply_collapse_layout()
        self._set_visible(show)

    def _add_comp_card(self, item, rank):
        sera_hl = item.get("seraphine_highlight")
        card_tone = sera_hl["tone"] if sera_hl else None
        card = GlassCard(radius=11, active=(rank == 1 or bool(item.get("is_target"))), tone=card_tone)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(10, 8, 10, 8)
        cl.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(5)
        rk = QLabel(f"#{rank}")
        rk.setFont(qfont(10, True))
        rk_color = "#FF7A7A" if card_tone == "red" else (GOLD_BRIGHT_HEX if (rank == 1 or card_tone == "gold") else MUTED_HEX)
        rk.setStyleSheet(f"color: {rk_color};")
        top.addWidget(rk)
        nm = QLabel(item["name"])
        nm.setFont(qfont(10, True))
        nm.setStyleSheet(f"color: {FG_HEX};")
        top.addWidget(nm, 1)
        tag_text = f"{item['fit_pct']}%" + (f" · {item['pace_badge']}" if item.get("pace_badge") else "")
        top.addWidget(pill_badge(
            tag_text,
            color=GOLD_BRIGHT_HEX if rank == 1 else FG_SOFT_HEX,
            bg="rgba(229, 197, 122, 0.18)" if rank == 1 else "rgba(255, 255, 255, 0.07)",
            border="rgba(229, 197, 122, 0.40)" if rank == 1 else "rgba(255, 255, 255, 0.12)",
        ))
        if self.on_lock_comp and item.get("id"):
            top.addWidget(_mini_btn(
                "锁",
                lambda _=False, cid=item["id"]: self._handle_lock_comp(cid),
                active=(rank == 1),
                tooltip="锁定此阵容：立即开启专属商店高亮、星级追踪与海克斯定向评分",
            ))
        if self.on_exclude_comp and item.get("id"):
            top.addWidget(_mini_btn(
                "避",
                lambda _=False, cid=item["id"]: self._handle_exclude_comp(cid),
                active=False,
                tooltip="有同行：排除此阵容，立即重排备选转阵",
            ))
        cl.addLayout(top)

        if item.get("special_badge"):
            sp = QLabel("⚠ " + item["special_badge"])
            sp.setStyleSheet(f"color: {WARN_HEX}; font-size: 10px; font-weight: 700;")
            cl.addWidget(sp)

        if sera_hl:
            is_red = sera_hl["tone"] == "red"
            sh = QLabel(sera_hl["label"])
            sh.setWordWrap(True)
            if is_red:
                sh.setStyleSheet(
                    "background: rgba(255, 76, 76, 0.24); color: #FFB3B3; "
                    "border: 1px solid rgba(255, 96, 96, 0.72); border-radius: 6px; "
                    "padding: 3px 7px; font-size: 10.5px; font-weight: 700;"
                )
            else:
                sh.setStyleSheet(
                    f"background: rgba(245, 220, 155, 0.18); color: {GOLD_BRIGHT_HEX}; "
                    "border: 1px solid rgba(245, 220, 155, 0.58); border-radius: 6px; "
                    "padding: 3px 7px; font-size: 10.5px; font-weight: 700;"
                )
            cl.addWidget(sh)

        body = QHBoxLayout()
        body.setSpacing(5)
        targets = set(item.get("three_star_ids") or [])
        for unit in (item.get("key_units") or [])[:5]:
            body.addWidget(ChampionPortrait(unit, self.icon_cache, size=36, is_star=unit["id"] in targets))
        body.addStretch(1)

        meta = QVBoxLayout()
        meta.setSpacing(2)
        if item.get("sub_top"):
            st = QLabel(item["sub_top"])
            st.setAlignment(Qt.AlignmentFlag.AlignRight)
            st.setStyleSheet(
                f"color: {SUCCESS_HEX if item.get('sub_top_highlight') else GOLD_BRIGHT_HEX}; "
                "font-size: 11px; font-weight: 700;"
            )
            meta.addWidget(st)
        if item.get("sub_bottom"):
            sb = QLabel(item["sub_bottom"])
            sb.setAlignment(Qt.AlignmentFlag.AlignRight)
            sb.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            meta.addWidget(sb)
        body.addLayout(meta)
        cl.addLayout(body)

        detail = item.get("detail")
        if detail:
            card.hovered.connect(lambda entered, c=card, d=detail: self._card_hover(c, d, entered))
            card.clicked.connect(lambda c=card, d=detail: self._card_hover(c, d, True))
        self.structured_layout.addWidget(card)

    def _add_locked_card(self, payload):
        sera_hl = payload.get("seraphine_highlight")
        card_tone = sera_hl["tone"] if sera_hl else None
        card = GlassCard(radius=11, active=True, tone=card_tone)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(10, 8, 10, 9)
        cl.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(5)
        nm = QLabel("★ " + payload["name"])
        nm.setFont(qfont(10, True))
        nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(nm, 1)
        if payload.get("pace_badge"):
            top.addWidget(pill_badge(payload["pace_badge"]))
        if self.on_toggle_list:
            top.addWidget(_mini_btn("看推荐", lambda: self.on_toggle_list(True)))
        if self.on_lock_comp:
            top.addWidget(_mini_btn("解锁", lambda: self._handle_lock_comp(None)))
        cl.addLayout(top)

        roster = payload.get("roster") or []
        has_board = bool(payload.get("has_board_evidence"))
        in_combat = bool(payload.get("in_combat"))
        if roster:
            grid = QGridLayout()
            grid.setHorizontalSpacing(5)
            grid.setVerticalSpacing(5)
            for idx, unit in enumerate(roster[:10]):
                r, c = divmod(idx, 5)
                in_shop = bool(unit.get("in_shop"))
                owned = bool(unit.get("owned"))
                # Only dim unowned roster portraits during preparation phase, never during combat.
                dim = has_board and (not in_combat) and not owned and not in_shop
                uid_cur = unit.get("id")
                is_three = bool(unit.get("is_three_star"))
                click_cb = (
                    (lambda u=uid_cur, t=is_three: self.on_toggle_unit_star(u, t))
                    if (self.on_toggle_unit_star and uid_cur) else None
                )
                grid.addWidget(
                    ChampionPortrait(
                        unit, self.icon_cache, size=40,
                        is_star=is_three,
                        stars=int(unit.get("stars") or 0),
                        owned=owned, in_shop=in_shop, dim=dim, show_name=True,
                        on_click=click_cb,
                    ),
                    r, c, Qt.AlignmentFlag.AlignCenter,
                )
            cl.addLayout(grid)

        if payload.get("roster_progress_line"):
            pr = QLabel(payload["roster_progress_line"])
            pr.setWordWrap(True)
            pr.setStyleSheet(
                f"color: {FG_SOFT_HEX}; background: rgba(255, 255, 255, 0.04); "
                "border-radius: 6px; padding: 3px 7px; font-size: 10.5px; font-weight: 600;"
            )
            cl.addWidget(pr)
        if payload.get("unlock_line"):
            ul = QLabel("🔒 " + payload["unlock_line"])
            ul.setWordWrap(True)
            ul.setStyleSheet(
                "background: rgba(255, 166, 77, 0.18); color: #FFD29D; "
                "border: 1px solid rgba(255, 166, 77, 0.55); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
            )
            cl.addWidget(ul)
        if payload.get("emblem_line"):
            em = QLabel("✦ " + payload["emblem_line"])
            em.setWordWrap(True)
            em.setStyleSheet(
                f"background: rgba(186, 134, 252, 0.16); color: #E2C6FF; "
                "border: 1px solid rgba(186, 134, 252, 0.45); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
            )
            cl.addWidget(em)
        if payload.get("artifact_line"):
            ar = QLabel("✦ " + payload["artifact_line"])
            ar.setWordWrap(True)
            ar.setStyleSheet(
                "background: rgba(255, 179, 71, 0.16); color: #FFD18A; "
                "border: 1px solid rgba(255, 179, 71, 0.55); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
            )
            cl.addWidget(ar)

        if payload.get("shop_line"):
            lbl = QLabel("● " + payload["shop_line"])
            lbl.setStyleSheet(f"background: {SUCCESS_BG}; color: {SUCCESS_HEX}; border-radius: 7px; padding: 3px 8px; font-size: 11px; font-weight: 700;")
            cl.addWidget(lbl)
        if payload.get("idle_item_line"):
            idl = QLabel("⚡ " + payload["idle_item_line"])
            idl.setWordWrap(True)
            idl.setStyleSheet(
                "background: rgba(92, 200, 255, 0.16); color: #AEE6FF; "
                "border: 1px solid rgba(92, 200, 255, 0.50); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
            )
            cl.addWidget(idl)
        if payload.get("craft_line"):
            lbl = QLabel("◆ " + payload["craft_line"])
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"background: rgba(229, 197, 122, 0.14); color: {SUCCESS_HEX}; border-radius: 7px; padding: 3px 8px; font-size: 11px; font-weight: 700;")
            cl.addWidget(lbl)
        elif payload.get("slam_line"):
            lbl = QLabel("◆ " + payload["slam_line"])
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"background: rgba(72, 199, 142, 0.12); color: {SUCCESS_HEX}; border-radius: 7px; padding: 3px 8px; font-size: 10px; font-weight: 700;")
            cl.addWidget(lbl)
        if payload.get("craft_caution_line"):
            cc = QLabel("⚠ " + payload["craft_caution_line"])
            cc.setWordWrap(True)
            cc.setStyleSheet(
                "background: rgba(255, 179, 71, 0.16); color: #FFD18A; "
                "border: 1px solid rgba(255, 179, 71, 0.50); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10px; font-weight: 700;"
            )
            cl.addWidget(cc)
        if payload.get("carousel_line"):
            lbl = QLabel(payload["carousel_line"])
            lbl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
            cl.addWidget(lbl)
        if payload.get("reforge_line"):
            rf = QLabel("↻ " + payload["reforge_line"])
            rf.setWordWrap(True)
            rf.setStyleSheet(
                "background: rgba(92, 200, 255, 0.12); color: #7ED8FF; "
                "border: 1px solid rgba(92, 200, 255, 0.35); border-radius: 7px; "
                "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
            )
            cl.addWidget(rf)
        if payload.get("missing_gear_line"):
            lbl = QLabel(payload["missing_gear_line"])
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
            cl.addWidget(lbl)
        if sera_hl:
            is_red = sera_hl["tone"] == "red"
            sa = QLabel(sera_hl["label"])
            sa.setWordWrap(True)
            if is_red:
                sa.setStyleSheet(
                    "background: rgba(255, 76, 76, 0.24); color: #FFB3B3; "
                    "border: 1px solid rgba(255, 96, 96, 0.75); border-radius: 7px; "
                    "padding: 4px 8px; font-size: 11px; font-weight: 700;"
                )
            else:
                sa.setStyleSheet(
                    f"background: rgba(245, 220, 155, 0.18); color: {GOLD_BRIGHT_HEX}; "
                    "border: 1px solid rgba(245, 220, 155, 0.60); border-radius: 7px; "
                    "padding: 4px 8px; font-size: 11px; font-weight: 700;"
                )
            cl.addWidget(sa)
        if payload.get("tempo_compact"):
            tl = QLabel("运营：" + payload["tempo_compact"])
            tl.setWordWrap(True)
            tl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10.5px; font-weight: 600;")
            cl.addWidget(tl)
        if payload.get("pacing_hint") and payload["pacing_hint"] != payload.get("seraphine_alert"):
            lbl = QLabel("节奏：" + payload["pacing_hint"])
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"background: rgba(255, 255, 255, 0.045); color: {FG_SOFT_HEX}; border-radius: 7px; padding: 4px 8px; font-size: 11px;")
            cl.addWidget(lbl)

        detail = payload.get("detail")
        if detail:
            card.hovered.connect(lambda entered, c=card, d=detail: self._card_hover(c, d, entered))
            card.clicked.connect(lambda c=card, d=detail: self._card_hover(c, d, True))
        self.structured_layout.addWidget(card)

    def _add_augment_card(self, item, rank):
        fit_tone = item.get("fit_tone")
        card = GlassCard(radius=11, active=(rank == 1 or bool(item.get("is_owned"))))
        cl = QVBoxLayout(card)
        cl.setContentsMargins(10, 8, 10, 8)
        cl.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(6)
        prefix = "✓ 已选" if item.get("is_owned") else ("★ 首选" if rank == 1 else f"#{rank}")
        pr = QLabel(prefix)
        pr.setFont(qfont(9, True))
        pr.setStyleSheet(f"color: {SUCCESS_HEX if item.get('is_owned') else (GOLD_BRIGHT_HEX if rank == 1 else MUTED_HEX)};")
        top.addWidget(pr)
        nm = QLabel(item["name"])
        nm.setFont(qfont(10, True))
        nm.setStyleSheet(f"color: {FG_HEX};")
        top.addWidget(nm, 1)
        if fit_tone == "good":
            top.addWidget(pill_badge(item["tags"], color=SUCCESS_HEX, bg="rgba(72,199,142,0.16)", border="rgba(72,199,142,0.42)"))
        elif fit_tone == "warn":
            top.addWidget(pill_badge(item["tags"], color="#FF9B8A", bg="rgba(255,107,107,0.16)", border="rgba(255,107,107,0.42)"))
        elif fit_tone == "gold":
            top.addWidget(pill_badge(item["tags"], color=GOLD_BRIGHT_HEX, bg="rgba(229,197,122,0.22)", border="rgba(229,197,122,0.55)"))
        else:
            top.addWidget(pill_badge(item["tags"]))
        cl.addLayout(top)
        if item.get("fit_summary"):
            fs = QLabel(item["fit_summary"])
            fs.setWordWrap(True)
            fs_color = "#FF9B8A" if fit_tone == "warn" else (SUCCESS_HEX if fit_tone == "good" else GOLD_BRIGHT_HEX)
            fs.setStyleSheet(f"color: {fs_color}; font-size: 10px; font-weight: 600;")
            cl.addWidget(fs)
        if item.get("recommended_comps_line"):
            rc = QLabel(item["recommended_comps_line"])
            rc.setWordWrap(True)
            rc.setStyleSheet(
                "background: rgba(92, 200, 255, 0.13); color: #9CE0FF; "
                "border: 1px solid rgba(92, 200, 255, 0.36); border-radius: 6px; "
                "padding: 2px 6px; font-size: 10px; font-weight: 700;"
            )
            cl.addWidget(rc)
        if item.get("unlocks") and not item.get("recommended_comps_line"):
            ul = QLabel(item["unlocks"])
            ul.setStyleSheet(f"color: {WARN_HEX}; font-size: 10px; font-weight: 700;")
            cl.addWidget(ul)
        detail = item.get("detail")
        if detail:
            card.hovered.connect(lambda entered, c=card, d=detail: self._card_hover(c, d, entered))
        if item.get("id") and self.on_pick_augment:
            card.clicked.connect(lambda aid=item["id"], ucid=item.get("unlocks_comp_id"): self._handle_pick_augment(aid, ucid))
        self.structured_layout.addWidget(card)

    def _add_artifact_card(self, item, rank):
        fit_tone = item.get("fit_tone")
        card = GlassCard(radius=11, active=(rank == 1), tone="gold" if fit_tone == "gold" else None)
        cl = QHBoxLayout(card)
        cl.setContentsMargins(9, 7, 9, 7)
        cl.setSpacing(8)
        pix = self.icon_cache.get(item.get("id"), 30, item=True, radius=6)
        if pix:
            ic = QLabel()
            ic.setPixmap(pix)
            ic.setFixedSize(30, 30)
            ic.setStyleSheet("border: 1.5px solid rgba(255, 179, 71, 0.70); border-radius: 6px;")
            cl.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)
        top = QHBoxLayout()
        top.setSpacing(5)
        pr = QLabel("★ 首选" if rank == 1 else f"#{rank}")
        pr.setFont(qfont(9, True))
        pr.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if rank == 1 else MUTED_HEX};")
        top.addWidget(pr)
        nm = QLabel(item["name"])
        nm.setFont(qfont(10, True))
        nm.setStyleSheet(f"color: {FG_HEX};")
        top.addWidget(nm, 1)
        if fit_tone == "gold":
            top.addWidget(pill_badge(item["tags"], color=GOLD_BRIGHT_HEX, bg="rgba(229,197,122,0.22)", border="rgba(229,197,122,0.55)"))
        elif fit_tone == "good":
            top.addWidget(pill_badge(item["tags"], color=SUCCESS_HEX, bg="rgba(72,199,142,0.16)", border="rgba(72,199,142,0.42)"))
        elif fit_tone == "warn":
            top.addWidget(pill_badge(item["tags"], color="#FF9B8A", bg="rgba(255,107,107,0.16)", border="rgba(255,107,107,0.42)"))
        else:
            top.addWidget(pill_badge(item["tags"]))
        col.addLayout(top)
        if item.get("summary"):
            sm = QLabel(item["summary"])
            sm.setWordWrap(True)
            sm_color = "#FF9B8A" if fit_tone == "warn" else (GOLD_BRIGHT_HEX if fit_tone == "gold" else (SUCCESS_HEX if fit_tone == "good" else FG_SOFT_HEX))
            sm.setStyleSheet(f"color: {sm_color}; font-size: 10px; font-weight: 600;")
            col.addWidget(sm)
        if item.get("advice_line"):
            adv_txt = str(item["advice_line"])
            adv = QLabel(adv_txt)
            adv.setWordWrap(True)
            adv_color = "#FFB86C" if "⚠" in adv_txt else "#7CF0BD"
            adv.setStyleSheet(f"color: {adv_color}; font-size: 9.5px; font-weight: 600;")
            col.addWidget(adv)
        cl.addLayout(col, 1)
        detail = item.get("detail")
        if detail:
            card.hovered.connect(lambda entered, c=card, d=detail: self._card_hover(c, d, entered))
        self.structured_layout.addWidget(card)

    def _add_owned_augments_row(self, payload):
        pending = payload.get("pending_aug_pick") or []
        if pending and self.on_pick_augment:
            prow = QHBoxLayout()
            prow.setSpacing(4)
            pl = QLabel("刚选了？")
            pl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 10px; font-weight: 700;")
            prow.addWidget(pl)
            for opt in pending[:3]:
                prow.addWidget(_mini_btn(
                    opt["name"],
                    lambda _=False, x=opt["id"]: self._handle_pick_augment(x, None),
                    active=True,
                    tooltip="轻点补记本轮所选海克斯",
                ))
            if self.on_dismiss_pending_aug:
                prow.addWidget(_mini_btn("×", self.on_dismiss_pending_aug, tooltip="忽略"))
            prow.addStretch(1)
            self.structured_layout.addLayout(prow)
        chips = payload.get("owned_augment_chips") or []
        if not chips:
            if payload.get("owned_aug_line"):
                al = QLabel(payload["owned_aug_line"])
                al.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                self.structured_layout.addWidget(al)
            elif self.on_add_augment and not payload.get("stage1_compact") and not payload.get("is_stage1"):
                erow = QHBoxLayout()
                erow.setSpacing(4)
                el = QLabel("已选海克斯：暂无")
                el.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                erow.addWidget(el)
                erow.addWidget(_mini_btn(
                    "+ 补录",
                    self.on_add_augment,
                    tooltip="手动搜索并补录已选海克斯",
                ))
                erow.addStretch(1)
                self.structured_layout.addLayout(erow)
            return
        row = QHBoxLayout()
        row.setSpacing(4)
        lbl = QLabel("已选：")
        lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
        row.addWidget(lbl)
        for chip in chips[:4]:
            aid = chip["id"]
            name = chip["name"]
            if self.on_pick_augment:
                btn = _mini_btn(
                    f"{name} ×",
                    lambda _=False, x=aid: self._handle_pick_augment(x, None),
                    tooltip="点击移除该已选海克斯",
                )
                row.addWidget(btn)
            else:
                row.addWidget(pill_badge(name))
            sw_list = chip.get("switch_choices") or []
            if sw_list and self.on_switch_auto_augment:
                ids = [c["id"] for c in sw_list if c.get("id")]
                if len(ids) >= 2 and aid in ids:
                    nxt = ids[(ids.index(aid) + 1) % len(ids)]
                    nxt_name = next((c["name"] for c in sw_list if c["id"] == nxt), nxt)
                    row.addWidget(_mini_btn(
                        "换",
                        lambda _=False, o=aid, n=nxt: self.on_switch_auto_augment(o, n),
                        active=True,
                        tooltip=f"自动记录纠偏：切换为本轮另一个候选「{nxt_name}」",
                    ))
        if self.on_add_augment and len(chips) < 4:
            row.addWidget(_mini_btn(
                "+",
                self.on_add_augment,
                tooltip="手动搜索并补录已选海克斯",
            ))
        row.addStretch(1)
        self.structured_layout.addLayout(row)

    def _find_updated_detail(self, payload):
        if not self._active_detail:
            return payload.get("default_detail")
        if payload.get("mode") == "locked":
            return payload.get("detail")
        kind = self._active_detail.get("kind")
        if kind == "comp" and payload.get("mode") == "comps":
            cid = self._active_detail.get("comp_id")
            for item in payload.get("items", []):
                if item.get("id") == cid:
                    return item.get("detail")
        if kind == "augment" and payload.get("mode") == "augments":
            aid = self._active_detail.get("augment_id")
            for item in payload.get("items", []):
                if item.get("id") == aid:
                    return item.get("detail")
        return payload.get("default_detail")

    def update_structured(self, payload, show, catalog=None):
        self._catalog = catalog
        self._last_payload = payload
        self._default_detail = payload.get("default_detail")
        self.icon_cache.sync(catalog)
        self.structured_mode = True
        self.text = None
        signature = payload.get("signature")
        if signature != self.structured_signature:
            # Always clear pending/hovered card refs before swapping out child cards so _hover_timer never fires on deleted C++ widgets.
            self._hover_timer.stop()
            self._pending_hover = None
            self._hovered_card = None
            was_popup_visible = bool(self.detail_popup.visible)
            refreshed_popup = self._find_updated_detail(payload) if (self.detail_pinned or was_popup_visible) else None
            if not self.detail_pinned and not (was_popup_visible and refreshed_popup):
                self._hide_popup_now()
            self.structured_signature = signature

            # Build the entire new page OFF-TREE (detached QWidget) so the live visible layered window
            # NEVER has an empty 0-height intermediate state that collapses upward on Windows DWM!
            old_container = self.structured_container
            new_container = QWidget()
            new_container.setFixedWidth(max(200, OVERLAY_RICH_WIDTH - 20))
            new_layout = QVBoxLayout(new_container)
            new_layout.setContentsMargins(0, 2, 0, 0)
            new_layout.setSpacing(6)
            self.structured_layout = new_layout

            if payload.get('jev_tip'):
                tip = QLabel('Jev · ' + payload['jev_tip'])
                tip.setWordWrap(True)
                tip.setStyleSheet('color: #83DAD3; font-size: 12px; font-weight: 600;')
                self.structured_layout.addWidget(tip)

            mode = payload.get("mode", "comps")
            if mode == "augments":
                aug_bar = QHBoxLayout()
                aug_bar.setSpacing(6)
                tl = QLabel(payload.get("target_line") or "海克斯三选一推荐")
                tl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11px; font-weight: 700;")
                aug_bar.addWidget(tl, 1)
                if self.on_exit_augment:
                    aug_bar.addWidget(_mini_btn("← 返回阵容", self.on_exit_augment, active=True, tooltip="退出海克斯界面，回到当前盘面阵容推荐"))
                self.structured_layout.addLayout(aug_bar)
                for idx, item in enumerate(payload.get("items", [])[:3], 1):
                    self._add_augment_card(item, idx)
            elif mode == "artifacts":
                art_bar = QHBoxLayout()
                art_bar.setSpacing(6)
                tl = QLabel(payload.get("target_line") or "装备锻造器推荐")
                tl.setStyleSheet("color: #FFD18A; font-size: 11px; font-weight: 700;")
                art_bar.addWidget(tl, 1)
                if self.on_exit_augment:
                    art_bar.addWidget(_mini_btn("← 返回阵容", self.on_exit_augment, active=True, tooltip="退出装备选择界面，回到当前盘面阵容推荐"))
                self.structured_layout.addLayout(art_bar)
                for idx, item in enumerate(payload.get("items", [])[:5], 1):
                    self._add_artifact_card(item, idx)
            elif mode == "locked":
                self._add_locked_card(payload)
                self._add_owned_augments_row(payload)
            else:
                if payload.get("has_target") and self.on_toggle_list:
                    bar = QHBoxLayout()
                    lbl = QLabel("当前预览 Top 3 推荐")
                    lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                    bar.addWidget(lbl, 1)
                    bar.addWidget(_mini_btn("返回锁阵专注", lambda: self.on_toggle_list(False), active=True))
                    self.structured_layout.addLayout(bar)
                elif payload.get("is_stage1") and not payload.get("stage1_compact") and self.on_toggle_list:
                    bar = QHBoxLayout()
                    lbl = QLabel("一阶段参考方向预览")
                    lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                    bar.addWidget(lbl, 1)
                    bar.addWidget(_mini_btn("返回极简", lambda: self.on_toggle_list(False), active=True))
                    self.structured_layout.addLayout(bar)
                if payload.get("opener_banner"):
                    banner = QLabel(payload["opener_banner"])
                    banner.setWordWrap(True)
                    banner.setStyleSheet(
                        f"background: {BG_HEX}; color: {GOLD_BRIGHT_HEX}; "
                        f"border: 1px solid {GOLD_DIM_HEX}; border-left: 3px solid {GOLD_HEX}; "
                        "border-radius: 7px; padding: 4px 8px; font-size: 10.5px; font-weight: 700;"
                    )
                    self.structured_layout.addWidget(banner)
                bought_badges = payload.get("opener_bought_badges") or []
                if bought_badges:
                    brow = QHBoxLayout()
                    brow.setSpacing(4)
                    bl = QLabel("已购：")
                    bl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                    brow.addWidget(bl)
                    for b in bought_badges[:5]:
                        pix = self.icon_cache.get(b["id"], 16, item=False, radius=4)
                        brow.addWidget(_BoughtUnitChip(
                            b["id"], b["name"], b["count"], pix,
                            on_adjust=self.on_adjust_stage1_bought,
                        ))
                    brow.addStretch(1)
                    self.structured_layout.addLayout(brow)
                if payload.get("emblem_line"):
                    em = QLabel("✦ " + payload["emblem_line"])
                    em.setWordWrap(True)
                    em.setStyleSheet(
                        "background: rgba(186, 134, 252, 0.16); color: #E2C6FF; "
                        "border: 1px solid rgba(186, 134, 252, 0.45); border-radius: 7px; "
                        "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
                    )
                    self.structured_layout.addWidget(em)
                if payload.get("artifact_line"):
                    ar = QLabel("✦ " + payload["artifact_line"])
                    ar.setWordWrap(True)
                    ar.setStyleSheet(
                        "background: rgba(255, 179, 71, 0.16); color: #FFD18A; "
                        "border: 1px solid rgba(255, 179, 71, 0.55); border-radius: 7px; "
                        "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
                    )
                    self.structured_layout.addWidget(ar)
                items = payload.get("items", [])
                if payload.get("stage1_compact"):
                    if payload.get("stage1_preview_line"):
                        prow = QHBoxLayout()
                        prow.setSpacing(5)
                        pl = QLabel(payload["stage1_preview_line"])
                        pl.setWordWrap(True)
                        pl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                        prow.addWidget(pl, 1)
                        if self.on_toggle_list:
                            prow.addWidget(_mini_btn(
                                "看阵容",
                                lambda: self.on_toggle_list(True),
                                tooltip="提前展开 Top 3 阵容推荐",
                            ))
                        self.structured_layout.addLayout(prow)
                elif not items:
                    empty = QLabel("等待识别更多盘面线索…")
                    empty.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px; padding: 10px 0;")
                    self.structured_layout.addWidget(empty)
                else:
                    for idx, item in enumerate(items[:3], 1):
                        self._add_comp_card(item, idx)
                if payload.get("excluded_count") and self.on_clear_excluded:
                    ex_bar = QHBoxLayout()
                    el = QLabel(f"已避开 {payload['excluded_count']} 套同行阵容")
                    el.setStyleSheet(f"color: {WARN_HEX}; font-size: 10px; font-weight: 700;")
                    ex_bar.addWidget(el, 1)
                    ex_bar.addWidget(_mini_btn("全部恢复", self.on_clear_excluded))
                    self.structured_layout.addLayout(ex_bar)
                if payload.get("craft_line"):
                    cl = QLabel("◆ " + payload["craft_line"])
                    cl.setWordWrap(True)
                    cl.setStyleSheet(f"background: {SUCCESS_BG}; color: {SUCCESS_HEX}; border-radius: 8px; padding: 4px 8px; font-size: 11px; font-weight: 700;")
                    self.structured_layout.addWidget(cl)
                if payload.get("slam_line"):
                    sl = QLabel("◆ " + payload["slam_line"])
                    sl.setWordWrap(True)
                    sl.setStyleSheet(f"background: rgba(72, 199, 142, 0.11); color: {SUCCESS_HEX}; border-radius: 8px; padding: 3px 8px; font-size: 10px; font-weight: 700;")
                    self.structured_layout.addWidget(sl)
                if payload.get("carousel_line"):
                    cr = QLabel(payload["carousel_line"])
                    cr.setStyleSheet(f"background: rgba(255, 255, 255, 0.045); color: {GOLD_BRIGHT_HEX}; border-radius: 8px; padding: 3px 8px; font-size: 11px; font-weight: 700;")
                    self.structured_layout.addWidget(cr)
                if payload.get("reforge_line"):
                    rf = QLabel("↻ " + payload["reforge_line"])
                    rf.setWordWrap(True)
                    rf.setStyleSheet(
                        "background: rgba(92, 200, 255, 0.12); color: #7ED8FF; "
                        "border: 1px solid rgba(92, 200, 255, 0.35); border-radius: 8px; "
                        "padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
                    )
                    self.structured_layout.addWidget(rf)
                if payload.get("shop_line"):
                    sh = QLabel(payload["shop_line"])
                    sh.setWordWrap(True)
                    sh.setStyleSheet(f"background: {SUCCESS_BG}; color: {SUCCESS_HEX}; border-radius: 8px; padding: 3px 8px; font-size: 11px; font-weight: 700;")
                    self.structured_layout.addWidget(sh)
                self._add_owned_augments_row(payload)
            if payload.get("footer"):
                ft = QLabel(payload["footer"])
                ft.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                self.structured_layout.addWidget(ft)

            # Deeply polish & activate the off-tree container BEFORE touching the visible overlay!
            _show_layout_widgets(new_layout)
            new_layout.invalidate()
            new_layout.activate()

            self.setUpdatesEnabled(False)
            try:
                old_idx = self.shell_layout.indexOf(old_container)
                if old_idx >= 0:
                    self.shell_layout.insertWidget(old_idx, new_container)
                else:
                    self.shell_layout.addWidget(new_container)
                self.structured_container = new_container
                if old_container is not None:
                    old_container.hide()
                    self.shell_layout.removeWidget(old_container)
                    old_container.setParent(None)
                    old_container.deleteLater()
                if show and (self.detail_pinned or was_popup_visible):
                    refreshed = refreshed_popup or self._find_updated_detail(payload)
                    if refreshed:
                        self._active_detail = refreshed
                        self.detail_popup.show_for(None, self, refreshed, self._catalog, pinned=self.detail_pinned)
                    elif not self.detail_pinned:
                        self._hide_popup_now()
                self._apply_collapse_layout()
            finally:
                self.setUpdatesEnabled(True)
        self._set_visible(show)

    def hide_overlay(self):
        self._set_visible(False)

    def close_overlay(self):
        self.detail_pinned = False
        self._hide_popup_now()
        self.detail_popup.close()
        self.close()
