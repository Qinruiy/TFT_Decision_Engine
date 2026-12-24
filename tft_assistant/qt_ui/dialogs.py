"""Scheme B Frosted Glass auxiliary dialogs: Augment Helper, Comp Plan, Settings, Diagnostics."""
from datetime import datetime
import json
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QProgressBar, QScrollArea, QSlider, QTabWidget, QVBoxLayout, QWidget,
)
from .localized import QDialog, QLabel, QLineEdit, QPushButton
from ..tw_text import ui_text

from .. import APP_VERSION, ISSUES_URL, RELEASES_URL, diagnostics as debug
from ..comp_library import CompLibrary
from ..data import DATA, atomic_json
from ..hotkeys import (
    CAPTURE_HOTKEY, QUICK_LOOKUP_HOTKEY, hotkey_conflict_warning,
    parse_hotkey, save_hotkey_config, vk_to_key_name,
)
from ..lookup import augment_search, comp_choices, compare_augments, component_plan, find_comp
from ..overlay_model import resolve_positioning
from .theme import (
    BG_HEX, FG_HEX, FG_SOFT_HEX, GOLD_BRIGHT_HEX, GOLD_HEX, MUTED_HEX,
    SUCCESS_HEX, WARN_HEX, apply_dark_titlebar, qfont,
)
from .widgets import (
    ChampionPortrait, ComponentTile, GlassCard, HexBoardWidget,
    PillToggle, QtIconCache, SegmentedSwitch, pill_badge,
)


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            _clear_layout(item.layout())


class QtCompDetailDialog(QDialog):
    """Full positioning hex board & interactive component deficit calculator."""

    def __init__(self, catalog, comp_id, *, source="auto", select_target=None, get_target=None, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.comp_id = str(comp_id)
        self.select_target = select_target
        self.get_target = get_target
        self.icon_cache = QtIconCache()
        self.icon_cache.sync(catalog)
        self.owned = {}
        self.tiles = {}

        comp = find_comp(catalog, self.comp_id)
        lib_source = source if source in ("metatft", "academy") else (
            "academy" if (comp and comp.get("provider") == "TFT Academy") else "metatft"
        )
        self.library = CompLibrary(catalog, lib_source)
        self.details = self.library.details(self.comp_id) if self.comp_id in self.library.comps else None

        self.setWindowTitle(f"完整站位与散件计算 · {self.details['name'] if self.details else comp_id}")
        self.resize(860, 720)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("dlgScrollInner")
        inner.setStyleSheet("#dlgScrollInner { background: transparent; }")
        self.body = QVBoxLayout(inner)
        self.body.setContentsMargins(0, 0, 6, 0)
        self.body.setSpacing(10)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        if not self.details:
            self.body.addWidget(QLabel("当前赛季资料中未找到该阵容。"))
            return

        # Header
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QHBoxLayout(hcard)
        hl.setContentsMargins(14, 10, 14, 10)
        title = QLabel(self.details["name"] + (" · " + self.details["chinese_subtitle"] if self.details.get("chinese_subtitle") else ""))
        title.setFont(qfont(13, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hl.addWidget(title, 1)
        hl.addWidget(pill_badge(self.details["pace_badge"]))
        if select_target:
            self.pin_btn = QPushButton()
            self.pin_btn.setProperty("variant", "primary")
            self.pin_btn.clicked.connect(self._toggle_target)
            self._sync_target()
            hl.addWidget(self.pin_btn)
        self.body.addWidget(hcard)

        # Hex Positioning Board
        board = resolve_positioning(self.details, catalog)
        if board and board.get("cells"):
            bcard = GlassCard(radius=12, clickable=False)
            bl = QVBoxLayout(bcard)
            bl.setContentsMargins(14, 10, 14, 12)
            bl.setSpacing(6)
            bt = QLabel(board["source_label"])
            bt.setFont(qfont(10, True))
            bt.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            bl.addWidget(bt)
            bl.addWidget(HexBoardWidget(board["cells"], self.icon_cache, height=230))
            self.body.addWidget(bcard)

        # Component Deficit Calculator
        ccard = GlassCard(radius=12, clickable=False)
        cl = QVBoxLayout(ccard)
        cl.setContentsMargins(14, 10, 14, 12)
        cl.setSpacing(8)
        ct = QLabel("散件缺口实时计算（左键 +1 / 右键 -1）")
        ct.setFont(qfont(10, True))
        ct.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        cl.addWidget(ct)

        trow = QHBoxLayout()
        trow.setSpacing(4)
        for iid, info in catalog.entities["items"].items():
            if "Component_" not in iid:
                continue
            tile = ComponentTile(iid, info["name"], self.icon_cache)
            tile.changed.connect(self._change_part)
            trow.addWidget(tile)
            self.tiles[iid] = tile
        clr = QPushButton("清空")
        clr.setProperty("variant", "ghost")
        clr.clicked.connect(self._clear_parts)
        trow.addWidget(clr)
        trow.addStretch(1)
        cl.addLayout(trow)

        self.plan_label = QLabel("")
        self.plan_label.setWordWrap(True)
        self.plan_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 12px;")
        cl.addWidget(self.plan_label)
        self.body.addWidget(ccard)
        self.body.addStretch(1)
        self._refresh_plan()

    def _sync_target(self):
        cur = str(self.get_target() or "") if self.get_target else ""
        self.pin_btn.setText("★ 已设为目标阵容" if cur == self.comp_id else "设为目标阵容")

    def _toggle_target(self):
        cur = str(self.get_target() or "") if self.get_target else ""
        self.select_target(None if cur == self.comp_id else self.comp_id)
        self._sync_target()

    def _change_part(self, iid, delta):
        c = max(0, min(99, self.owned.get(iid, 0) + delta))
        if c:
            self.owned[iid] = c
        else:
            self.owned.pop(iid, None)
        self.tiles[iid].set_count(c)
        self._refresh_plan()

    def _clear_parts(self):
        self.owned.clear()
        for t in self.tiles.values():
            t.set_count(0)
        self._refresh_plan()

    def _refresh_plan(self):
        try:
            plan = component_plan(self.catalog, self.comp_id, owned=self.owned)
        except ValueError as err:
            self.plan_label.setText(str(err))
            return
        req = " · ".join(f"{self.catalog.name(k)}×{v}" for k, v in plan["required"].items()) or "无"
        mis = " · ".join(f"{self.catalog.name(k)}×{v}" for k, v in plan["missing"].items()) or "全部齐备！"
        self.plan_label.setText(f"总需散件：{req}\n\n当前仍缺：{mis}")


class QtQuickAddAugmentDialog(QDialog):
    """Lightweight searchable picker to manually add a missing owned augment from the overlay."""

    def __init__(self, catalog, *, owned_ids=None, on_pick=None, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.owned_ids = set(owned_ids or ())
        self.on_pick = on_pick
        self.selected_id = None
        self.setWindowTitle("补录已选海克斯")
        self.resize(420, 480)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        hint = QLabel("输入海克斯关键词搜索，双击或点击下方条目即可补录：")
        hint.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        lay.addWidget(hint)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("例如：掷骰、摇钱树、DD街区、珠光莲花…")
        self.search_input.textChanged.connect(self._refresh)
        lay.addWidget(self.search_input)

        self.list_widget = QListWidget()
        self.list_widget.setStyleSheet(
            f"QListWidget {{ background: rgba(18, 20, 28, 220); color: {FG_HEX}; "
            "border: 1px solid rgba(229, 197, 122, 0.25); border-radius: 8px; padding: 4px; font-size: 12px; }"
            "QListWidget::item { padding: 6px 8px; border-radius: 5px; }"
            "QListWidget::item:selected { background: rgba(229, 197, 122, 0.22); color: #F7E1A0; }"
        )
        self.list_widget.itemDoubleClicked.connect(self._accept_item)
        lay.addWidget(self.list_widget, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.setProperty("variant", "ghost")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)
        add_btn = QPushButton("添加所选")
        add_btn.setProperty("variant", "gold")
        add_btn.clicked.connect(lambda: self._accept_item(self.list_widget.currentItem()))
        btns.addWidget(add_btn)
        lay.addLayout(btns)

        self._all_items = sorted(
            (
                (aid, str(ent.get("name") or catalog.name(aid)))
                for aid, ent in (catalog.entities.get("augments") or {}).items()
                if aid
            ),
            key=lambda p: p[1],
        )
        self._refresh("")
        self.search_input.setFocus()

    def _refresh(self, query):
        q = str(query or "").strip().casefold()
        self.list_widget.clear()
        count = 0
        for aid, name in self._all_items:
            if aid in self.owned_ids:
                continue
            norm_nm = name.replace("丶", "").replace("灬", "").replace("犭王", "狂").casefold()
            if q and (q not in name.casefold()) and (q not in norm_nm) and (q not in aid.casefold()) and q not in self.catalog.display_name(aid).casefold():
                continue
            item = QListWidgetItem(self.catalog.display_name(aid))
            item.setData(Qt.ItemDataRole.UserRole, aid)
            self.list_widget.addItem(item)
            count += 1
            if count >= 60:
                break
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)

    def _accept_item(self, item):
        if item is None:
            return
        aid = item.data(Qt.ItemDataRole.UserRole)
        if aid:
            self.selected_id = aid
            if self.on_pick:
                self.on_pick(aid, None)
            self.accept()


class QtAugmentHelperDialog(QDialog):
    """Offline Augment Tier Lookup & 3-choice comparator."""

    def __init__(self, catalog, target_comp=None, *, on_target=None, on_capture=None, on_pick_augment=None,
                 get_scan=None, get_owned_augments=None, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.on_target = on_target
        self.on_capture = on_capture
        self.on_pick_augment = on_pick_augment
        self.get_scan = get_scan
        self.get_owned_augments = get_owned_augments
        self.setWindowTitle("海克斯自查与三选一对比")
        self.resize(900, 680)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("目标阵容"))
        self.target_pairs = [(None, "保持灵活（无固定目标）"), *comp_choices(catalog)]
        self.target_box = QComboBox()
        for _, label in self.target_pairs:
            self.target_box.addItem(ui_text(label))
        cur_idx = next((i for i, (cid, _) in enumerate(self.target_pairs) if cid == target_comp), 0)
        self.target_box.setCurrentIndex(cur_idx)
        self.target_box.currentIndexChanged.connect(self._target_changed)
        top.addWidget(self.target_box, 1)

        top.addWidget(QLabel("阶段"))
        self.stage_box = QComboBox()
        self.stage_box.addItems([ui_text("自动"), "2-1", "3-2", "4-2"])
        self.stage_box.currentTextChanged.connect(lambda _: (self.compare(), self.search()))
        top.addWidget(self.stage_box)

        if on_capture:
            cap = QPushButton("扫描海克斯")
            cap.setProperty("variant", "primary")
            cap.clicked.connect(on_capture)
            top.addWidget(cap)
        lay.addLayout(top)

        # 3-slot input
        slots_row = QHBoxLayout()
        slots_row.setSpacing(8)
        self.slot_edits = []
        for idx in range(3):
            edit = QLineEdit()
            edit.setPlaceholderText(f"备选海克斯 {idx + 1}（输入中文名）")
            edit.textChanged.connect(self.compare)
            slots_row.addWidget(edit, 1)
            self.slot_edits.append(edit)
        lay.addLayout(slots_row)

        self.compare_label = QLabel("输入当轮三张海克斯名称（或点击上方「扫描海克斯」），立即按当前阶段与目标阵容排序。")
        self.compare_label.setWordWrap(True)
        self.compare_label.setStyleSheet(
            f"background: rgba(229,197,122,0.12); border: 1px solid rgba(229,197,122,0.35); "
            f"border-radius: 10px; padding: 10px 12px; color: {GOLD_BRIGHT_HEX}; font-size: 12px;"
        )
        lay.addWidget(self.compare_label)

        # Search tier list
        self.query_edit = QLineEdit()
        self.query_edit.setPlaceholderText("⌕  搜索本赛季全部海克斯名称或效果关键词…")
        self.query_edit.textChanged.connect(self.search)
        lay.addWidget(self.query_edit)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("dlgScrollInner")
        inner.setStyleSheet("#dlgScrollInner { background: transparent; }")
        self.results_layout = QVBoxLayout(inner)
        self.results_layout.setContentsMargins(0, 0, 6, 0)
        self.results_layout.setSpacing(6)
        scroll.setWidget(inner)
        lay.addWidget(scroll, 1)
        self.compare()
        self.search()

    def _current_target(self):
        return self.target_pairs[self.target_box.currentIndex()][0]

    def _current_stage(self):
        val = self.stage_box.currentText()
        return None if val == ui_text("自动") else val

    def set_target(self, target_comp):
        idx = next((i for i, (cid, _) in enumerate(self.target_pairs) if cid == target_comp), 0)
        if idx != self.target_box.currentIndex():
            self.target_box.blockSignals(True)
            self.target_box.setCurrentIndex(idx)
            self.target_box.blockSignals(False)
        self.compare()
        self.search()

    def _target_changed(self):
        if self.on_target:
            self.on_target(self._current_target())
        self.compare()
        self.search()

    def apply_choices(self, names, stage=None):
        if stage in ("2-1", "3-2", "4-2"):
            self.stage_box.setCurrentText(stage)
        for edit, name in zip(self.slot_edits, names):
            edit.setText(name or "")
        self.compare()

    def compare(self):
        raws = [e.text().strip() for e in self.slot_edits]
        if not any(raws):
            self.compare_label.setText("输入当轮三张海克斯名称（或游戏内按 F8 扫描海克斯画面），自动按评级与目标阵容动态调权排序。")
            return
        ids = [self.catalog.resolve(t, "augments") or "" if t else "" for t in raws]
        scan = self.get_scan() if self.get_scan else None
        owned = self.get_owned_augments() if self.get_owned_augments else None
        comp = compare_augments(
            self.catalog, ids, self._current_stage(), self._current_target(),
            bridge_academy=True, scan=scan, owned_augments=owned,
        )
        lines = [f"◆ {comp['action']}" + (f"（已按「{comp['target']}」调权）" if comp.get("target") else "")]
        ordered = list(comp.get("ranked", [])) + [r for r in comp.get("choices", []) if r.get("score") is None]
        for idx, row in enumerate(ordered[:3], 1):
            name = row.get("name") or "未匹配"
            tier = (row.get("rating") or {}).get("tier") or "无评级"
            fit_tag = f" · {row['fit_tag']}" if row.get("fit_tag") else ""
            unlocks = f" · ★{row['unlocks_comp']['unit'] or row['unlocks_comp']['name']}专属" if row.get("unlocks_comp") else ""
            reasons = "；".join(row.get("reasons") or [])
            lines.append(f"#{idx} {name}（{tier}级{fit_tag}{unlocks}）— {reasons}")
        self.compare_label.setText("\n".join(lines))

    def search(self):
        _clear_layout(self.results_layout)
        scan = self.get_scan() if self.get_scan else None
        owned = self.get_owned_augments() if self.get_owned_augments else None
        rows = augment_search(
            self.catalog, self.query_edit.text(), self._current_stage(), self._current_target(),
            limit=50, scan=scan, owned_augments=owned,
        )
        for row in rows:
            fit_tag = row.get("fit_tag")
            fit_tone = row.get("fit_tone")
            is_good = bool(row.get("related") or fit_tone in ("good", "gold"))
            card = GlassCard(radius=10, active=is_good, clickable=False)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(11, 8, 11, 8)
            cl.setSpacing(3)
            top = QHBoxLayout()
            nm = QLabel(row["name"])
            nm.setFont(qfont(10, True))
            nm.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if is_good else FG_HEX};")
            top.addWidget(nm, 1)
            tier = (row.get("rating") or {}).get("tier") or "无评级"
            if fit_tag:
                if fit_tone == "warn":
                    top.addWidget(pill_badge(fit_tag, color="#FF9B8A", bg="rgba(255,107,107,0.16)", border="rgba(255,107,107,0.42)"))
                elif fit_tone == "gold":
                    top.addWidget(pill_badge(fit_tag, color=GOLD_BRIGHT_HEX, bg="rgba(229,197,122,0.20)", border="rgba(229,197,122,0.52)"))
                else:
                    top.addWidget(pill_badge(fit_tag, color=SUCCESS_HEX, bg="rgba(72,199,142,0.16)", border="rgba(72,199,142,0.42)"))
            elif row.get("related"):
                top.addWidget(pill_badge("适配目标", color=SUCCESS_HEX, bg="rgba(72,199,142,0.16)", border="rgba(72,199,142,0.4)"))
            top.addWidget(pill_badge(f"{tier}级"))
            if self.on_pick_augment:
                pb = QPushButton("记为已选")
                pb.setProperty("variant", "mini")
                pb.clicked.connect(lambda _=False, aid=row["id"]: self.on_pick_augment(aid, None))
                top.addWidget(pb)
            cl.addLayout(top)
            if row.get("fit_summary"):
                fs = QLabel(row["fit_summary"])
                fs.setStyleSheet(f"color: {'#FF9B8A' if fit_tone == 'warn' else SUCCESS_HEX}; font-size: 10.5px; font-weight: 600;")
                cl.addWidget(fs)
            desc = QLabel.verbatim(row.get("description") or "")
            desc.setWordWrap(True)
            desc.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            cl.addWidget(desc)
            self.results_layout.addWidget(card)
        self.results_layout.addStretch(1)


class HotkeyRecorderEdit(QLineEdit):
    """Click-to-record custom hotkey input supporting single keys & Ctrl/Alt/Shift combinations."""

    _QT_KEY_MAP = {
        **{getattr(Qt.Key, f"Key_F{n}"): f"F{n}" for n in range(1, 13)},
        **{getattr(Qt.Key, f"Key_{chr(c)}"): chr(c) for c in range(ord("A"), ord("Z") + 1)},
        **{getattr(Qt.Key, f"Key_{d}"): str(d) for d in range(10)},
        Qt.Key.Key_QuoteLeft: "`",
        Qt.Key.Key_AsciiTilde: "`",
        Qt.Key.Key_Minus: "-",
        Qt.Key.Key_Equal: "=",
        Qt.Key.Key_BracketLeft: "[",
        Qt.Key.Key_BracketRight: "]",
        Qt.Key.Key_Backslash: "\\",
        Qt.Key.Key_Semicolon: ";",
        Qt.Key.Key_Apostrophe: "'",
        Qt.Key.Key_Comma: ",",
        Qt.Key.Key_Period: ".",
        Qt.Key.Key_Slash: "/",
        Qt.Key.Key_Tab: "Tab",
        Qt.Key.Key_CapsLock: "CapsLock",
        Qt.Key.Key_Space: "Space",
        Qt.Key.Key_PageUp: "PageUp",
        Qt.Key.Key_PageDown: "PageDown",
        Qt.Key.Key_Home: "Home",
        Qt.Key.Key_End: "End",
        Qt.Key.Key_Insert: "Insert",
        Qt.Key.Key_Delete: "Delete",
        Qt.Key.Key_Up: "Up",
        Qt.Key.Key_Down: "Down",
        Qt.Key.Key_Left: "Left",
        Qt.Key.Key_Right: "Right",
    }
    _MODIFIER_KEYS = {
        Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_AltGr,
    }

    def __init__(self, initial_key: str, *, on_error=None, parent=None):
        super().__init__(parent)
        self._value = str(initial_key or "")
        self._recording = False
        self._on_error = on_error
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedWidth(136)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击此框后，直接按下键盘上想要设置的单键或组合键（Esc 取消）")
        self.setText(self._value)
        self._apply_visual_state(False)

    def hotkey_value(self) -> str:
        return self._value

    def set_hotkey_value(self, value: str):
        self._value = str(value or "")
        self._recording = False
        self.setText(self._value)
        self._apply_visual_state(False)

    def _apply_visual_state(self, recording: bool):
        if recording:
            self.setStyleSheet(
                f"QLineEdit {{ background: rgba(229,197,122,0.16); border: 1.5px solid {GOLD_BRIGHT_HEX}; "
                f"border-radius: 9px; padding: 5px 8px; color: {GOLD_BRIGHT_HEX}; font-weight: 700; font-size: 12px; }}"
            )
        else:
            self.setStyleSheet(
                f"QLineEdit {{ background: rgba(255,255,255,0.06); border: 1px solid rgba(229,197,122,0.35); "
                f"border-radius: 9px; padding: 5px 8px; color: {FG_HEX}; font-weight: 700; font-size: 12px; }}"
            )

    def event(self, ev):
        if self._recording and ev.type() == QEvent.Type.KeyPress and ev.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            self.keyPressEvent(ev)
            return True
        return super().event(ev)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._recording = True
        self.setText("请按下快捷键…")
        self._apply_visual_state(True)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._recording = False
        self.setText(self._value)
        self._apply_visual_state(False)

    def keyPressEvent(self, event):
        if not self._recording:
            super().keyPressEvent(event)
            return
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._recording = False
            self.setText(self._value)
            self._apply_visual_state(False)
            self.clearFocus()
            event.accept()
            return
        if key in self._MODIFIER_KEYS:
            event.accept()
            return
        mods = event.modifiers()
        if mods & Qt.KeyboardModifier.MetaModifier:
            if self._on_error:
                self._on_error("不支持 Win 组合键，请改用 Ctrl / Alt / Shift 或功能键。")
            event.accept()
            return

        # Prefer raw Windows VK (works reliably even with Chinese IME active or Shift held)
        key_name = vk_to_key_name(event.nativeVirtualKey())
        if not key_name:
            if (mods & Qt.KeyboardModifier.KeypadModifier) and Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
                key_name = f"Num{key - Qt.Key.Key_0}"
            else:
                key_name = self._QT_KEY_MAP.get(key)
        if not key_name:
            if self._on_error:
                self._on_error("该按键暂不支持作为全局快捷键，请按 F1~F12、字母、数字、小键盘或常见符号键（如 `）。")
            event.accept()
            return

        parts = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            parts.append("Ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            parts.append("Alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            parts.append("Shift")
        parts.append(key_name)
        candidate = "+".join(parts)
        try:
            canon, _, _ = parse_hotkey(candidate)
        except ValueError as err:
            if self._on_error:
                self._on_error(str(err))
            event.accept()
            return

        self.set_hotkey_value(canon)
        self.clearFocus()
        if self._on_error:
            warn = hotkey_conflict_warning(canon)
            self._on_error(f"⚠ {warn}" if warn else "")
        event.accept()


class QtSettingsDialog(QDialog):
    """Season Data, Hotkeys, Overlay Opacity, and Shop Highlight / Reminder Toggle Settings."""

    def __init__(self, app_ref, parent=None):
        super().__init__(parent)
        self.app_ref = app_ref
        self.setWindowTitle("数据、热键与悬浮窗设置")
        self.resize(760, 650)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)

        # Tab 1: Data, Overlay & Hotkeys
        data_tab = QWidget()
        dl = QVBoxLayout(data_tab)
        dl.setSpacing(10)

        # Overlay opacity + shop highlight + reset position
        ocard = GlassCard(radius=11, clickable=False)
        ol = QVBoxLayout(ocard)
        ol.setContentsMargins(14, 11, 14, 11)
        ol.setSpacing(8)
        oh = QHBoxLayout()
        ot = QLabel("游戏内悬浮窗与商店提醒")
        ot.setFont(qfont(10, True))
        ot.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        oh.addWidget(ot, 1)
        cur_pct = int(round(app_ref.overlay_opacity * 100))
        self.op_val = QLabel(f"透明度 {cur_pct}%")
        self.op_val.setStyleSheet(f"color: {FG_HEX}; font-weight: 700; font-size: 12px;")
        oh.addWidget(self.op_val)
        ol.addLayout(oh)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(65, 100)
        slider.setValue(cur_pct)
        slider.valueChanged.connect(self._opacity_changed)
        ol.addWidget(slider)

        shop_row = QHBoxLayout()
        shop_row.setSpacing(14)
        self.shop_hl_toggle = PillToggle("商店底部核心卡穿透高亮框")
        self.shop_hl_toggle.setChecked(bool(app_ref.shop_highlight_enabled))
        self.shop_hl_toggle.toggled.connect(lambda c: self._on_tab1_shop_toggle("shop_highlight", c))
        shop_row.addWidget(self.shop_hl_toggle)
        self.shop_snd_toggle = PillToggle("刷到核心卡轻提示音")
        self.shop_snd_toggle.setChecked(bool(app_ref.shop_sound_enabled))
        self.shop_snd_toggle.toggled.connect(lambda c: self._on_tab1_shop_toggle("shop_sound", c))
        shop_row.addWidget(self.shop_snd_toggle)
        shop_row.addStretch(1)
        reset_pos = QPushButton("重置悬浮窗位置")
        reset_pos.setProperty("variant", "ghost")
        reset_pos.clicked.connect(app_ref.reset_overlay_position)
        shop_row.addWidget(reset_pos)
        calib_btn = QPushButton("画面坐标校准与自检")
        calib_btn.setProperty("variant", "gold")
        calib_btn.clicked.connect(app_ref.show_calibration)
        shop_row.addWidget(calib_btn)
        ol.addLayout(shop_row)

        rec_row = QHBoxLayout()
        rec_row.setSpacing(10)
        self.rec_mode_toggle = PillToggle("录屏演示模式（允许 OBS / 录屏与截图捕获悬浮窗）")
        self.rec_mode_toggle.setChecked(bool(getattr(app_ref, "recording_mode", False)))
        self.rec_mode_toggle.toggled.connect(lambda c: self._on_tab1_shop_toggle("recording_mode", c))
        rec_row.addWidget(self.rec_mode_toggle)
        rec_hint = QLabel("录演示视频时开启；默认关闭以防遮挡识别")
        rec_hint.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        rec_row.addWidget(rec_hint, 1)
        ol.addLayout(rec_row)

        sort_row = QHBoxLayout()
        sort_row.setSpacing(10)
        sort_lbl = QLabel("阵容推荐排序偏好")
        sort_lbl.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; font-weight: 700;")
        sort_row.addWidget(sort_lbl)
        self.goal_pref_switch = SegmentedSwitch(
            {"win": "吃鸡优先", "top4": "前四优先", "placement": "均衡排序"},
            getattr(app_ref.state, "comp_goal", "placement"),
        )
        self.goal_pref_switch.changed.connect(app_ref.set_comp_goal)
        sort_row.addWidget(self.goal_pref_switch)
        sort_hint = QLabel("盘面符合度相同时按此策略排序，与主界面实时同步")
        sort_hint.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        sort_row.addWidget(sort_hint, 1)
        ol.addLayout(sort_row)
        dl.addWidget(ocard)

        # Custom Hotkeys Card
        hkcard = GlassCard(radius=11, clickable=False)
        hkl = QVBoxLayout(hkcard)
        hkl.setContentsMargins(14, 11, 14, 11)
        hkl.setSpacing(8)
        hkt = QLabel("自定义全局快捷键（点击输入框直接按键录入，实时生效无需重启）")
        hkt.setFont(qfont(10, True))
        hkt.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hkl.addWidget(hkt)

        hk_row = QHBoxLayout()
        hk_row.setSpacing(8)
        hk_row.addWidget(QLabel("小建议悬浮窗"))
        self.ql_key_edit = HotkeyRecorderEdit(
            app_ref.hotkey_config.get("quick_lookup", QUICK_LOOKUP_HOTKEY),
            on_error=self._show_hk_warn,
        )
        hk_row.addWidget(self.ql_key_edit)

        hk_row.addWidget(QLabel("盘面扫描"))
        self.cap_key_edit = HotkeyRecorderEdit(
            app_ref.hotkey_config.get("capture", CAPTURE_HOTKEY),
            on_error=self._show_hk_warn,
        )
        hk_row.addWidget(self.cap_key_edit)

        apply_hk = QPushButton("应用快捷键")
        apply_hk.setProperty("variant", "gold")
        apply_hk.clicked.connect(self._apply_hotkeys)
        hk_row.addWidget(apply_hk)

        reset_hk = QPushButton("默认 F7/F8")
        reset_hk.setProperty("variant", "ghost")
        reset_hk.clicked.connect(self._reset_hotkeys)
        hk_row.addWidget(reset_hk)
        hk_row.addStretch(1)
        hkl.addLayout(hk_row)
        self.hk_hint = QLabel("支持任意单键（如 F1~F12、`、Tab、Home、Num1）或 Ctrl / Alt / Shift 组合键；按 Esc 取消录入。")
        self.hk_hint.setWordWrap(True)
        self.hk_hint.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        hkl.addWidget(self.hk_hint)
        dl.addWidget(hkcard)

        # Season Data controls
        scard = GlassCard(radius=11, clickable=False)
        sl = QVBoxLayout(scard)
        sl.setContentsMargins(14, 11, 14, 11)
        sl.setSpacing(8)
        st = QLabel("当前赛季公开数据包（MetaTFT + TFT Academy + Data Dragon）")
        st.setFont(qfont(10, True))
        st.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        sl.addWidget(st)
        cat = app_ref.ranking_catalog or app_ref.catalog
        info = f"当前已加载：S{cat.season} · 补丁 {cat.patch} · Data Dragon {cat.version}" if cat else "尚未加载本地数据包"
        sl.addWidget(QLabel(info))
        brow = QHBoxLayout()
        upd = QPushButton("立即更新榜单与补丁")
        upd.setProperty("variant", "primary")
        upd.clicked.connect(lambda: app_ref.update_comp_rankings(manual=True))
        brow.addWidget(upd)
        load_btn = QPushButton("加载本地 catalog.json")
        load_btn.clicked.connect(self._load_pack)
        brow.addWidget(load_btn)
        upd_btn = QPushButton(f"检查软件更新 (v{APP_VERSION})")
        upd_btn.setProperty("variant", "ghost")
        upd_btn.setToolTip("检查是否有新版程序，支持一键下载并原地自动升级")
        upd_btn.clicked.connect(lambda: self.app_ref.open_update_dialog(parent=self))
        brow.addWidget(upd_btn)
        log_btn = QPushButton("更新日志")
        log_btn.setProperty("variant", "ghost")
        log_btn.setToolTip("离线查看各版本更新内容（无需访问 GitHub）")
        log_btn.clicked.connect(lambda: self.app_ref.open_changelog_dialog(parent=self))
        brow.addWidget(log_btn)
        brow.addStretch(1)
        sl.addLayout(brow)
        dl.addWidget(scard)
        dl.addStretch(1)
        self.tabs.addTab(data_tab, ui_text("悬浮窗 · 热键 · 赛季数据"))

        # Tab 2: Granular Shop Highlight & Helper Toggle Switches
        toggles_tab = QWidget()
        tl_outer = QVBoxLayout(toggles_tab)
        tl_outer.setContentsMargins(0, 6, 0, 4)
        tl_outer.setSpacing(8)

        tscroll = QScrollArea()
        tscroll.setWidgetResizable(True)
        thost = QWidget()
        thost.setObjectName("settingsTogglesHost")
        thost.setStyleSheet("#settingsTogglesHost { background: transparent; }")
        tl = QVBoxLayout(thost)
        tl.setContentsMargins(2, 2, 8, 6)
        tl.setSpacing(10)

        prefs = dict(getattr(app_ref, "overlay_prefs", None) or {})
        self.pref_toggles = {}

        def _add_toggle_card(title, subtitle, items):
            card = GlassCard(radius=11, clickable=False)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 10, 14, 10)
            cl.setSpacing(7)
            hdr = QLabel(title)
            hdr.setFont(qfont(10, True))
            hdr.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            cl.addWidget(hdr)
            if subtitle:
                sub = QLabel(subtitle)
                sub.setWordWrap(True)
                sub.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
                cl.addWidget(sub)
            for key, label, desc in items:
                row = QHBoxLayout()
                row.setSpacing(10)
                tog = PillToggle(label)
                tog.setChecked(bool(prefs.get(key, False if key in ("shop_sound", "recording_mode") else True)))
                tog.toggled.connect(lambda checked, k=key: self._on_pref_toggled(k, checked))
                self.pref_toggles[key] = tog
                row.addWidget(tog)
                if desc:
                    dlbl = QLabel(desc)
                    dlbl.setWordWrap(True)
                    dlbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
                    row.addWidget(dlbl, 1)
                else:
                    row.addStretch(1)
                cl.addLayout(row)
            tl.addWidget(card)

        _add_toggle_card(
            "1-1 ~ 1-3 野怪期开局留牌与商店高亮（未锁阵）",
            "仅在 1 阶段未锁阵时生效，进入 2-1 自动退出；每一项均可单独开关，避免干扰判断。",
            [
                ("opener_enabled", "1 阶段开局定调横条与留牌提示（总开关）", "关闭后 1 阶段不显示开局定调条与开局商店框"),
                ("opener_pair", "★ 对子 / 合二星（亮金框）", "商店同刷多张，或与场上/已买备战席 1–2 费凑对、合二星"),
                ("opener_econ", "S19 经济卡：真伤收菜 / 大触掉钱（琥珀金框）", "发赛娜、艾克或真伤纹章时高亮真伤收菜，以及俄洛伊（大触掉钱）"),
                ("opener_holder", "散件联动带装打工卡（冰蓝框）", "按已爆散件偏向标出带物装 / 法装 / 肉装打工卡"),
                ("opener_frontline", "优质前排兜底（冰蓝框）", "上述命中不足 2 张时，兜底提示护卫 / 主宰前排"),
            ],
        )

        _add_toggle_card(
            "锁阵商店穿透高亮与提示音（锁阵专注模式）",
            "锁定目标阵容后，在底部商店 5 格上绘制不拦截鼠标点击的穿透高亮框。",
            [
                ("shop_highlight", "商店底部穿透高亮框（总开关）", "控制所有底部商店穿透高亮框显示"),
                ("shop_hl_priority", "★ 追三核心卡（亮金框）", "标记需要优先 D 三星的主C / 主坦卡（已三星自动停亮）"),
                ("shop_hl_core", "阵容核心卡（翠绿框）", "标记目标阵容中尚未二星的核心棋子（已二星且无需追三自动停亮）"),
                ("shop_hl_early", "1–3 阶段打工过渡卡（冰蓝框）", "阵容未成型前提示过渡打工卡，成型后自动隐藏"),
                ("shop_sound", "刷到核心卡轻提示音", "刷出追三或核心卡时播放轻柔提示音（打工卡不响）"),
            ],
        )

        _add_toggle_card(
            "悬浮窗辅助提示与自动化",
            "按个人习惯自由开关悬浮窗内的额外提醒模块与自动巡检功能（即时生效并自动保存）。",
            [
                ("auto_board_scan", "自动静默巡检盘面（1 阶段 3 秒 / 2 阶段起 5 秒）", "关闭后仅在按扫描快捷键或点悬浮窗「刷新」时扫描"),
                ("auto_new_match", "新对局自动重置状态", "切到下一局 1 阶段时自动解开旧锁阵、清空旧海克斯与装备"),
                ("show_seraphine_alert", "2-1 ~ 2-3 萨勒芬妮解锁高亮提醒", "含萨勒芬妮阵容在 2-1~2-2 金标、2-3 首选红标提醒 D 4 次"),
                ("show_reforge_hint", "重铸器多余散件重铸建议", "检测到备战席有重铸器时，计算重铸命中率并注明副C用途"),
                ("show_slam_hint", "万能抢血成装合成提示", "未锁阵时提示当前散件最百搭的通用抢血大件"),
                ("show_pacing_hint", "锁阵节奏与升人口/D牌提示", "在锁阵专注卡片底部展示升人口节点与经济节奏建议"),
                ("recording_mode", "录屏演示模式（允许录屏/截图捕获悬浮窗）", "开启后 OBS / 录屏软件 / 截图工具可录到悬浮窗、详情弹窗与商店高亮框"),
            ],
        )
        tl.addStretch(1)
        tscroll.setWidget(thost)
        tl_outer.addWidget(tscroll, 1)

        tfoot = QHBoxLayout()
        tfoot.addWidget(QLabel("所有开关改动均即时生效并自动保存。"))
        tfoot.addStretch(1)
        reset_toggles_btn = QPushButton("恢复全部默认开关")
        reset_toggles_btn.setProperty("variant", "ghost")
        reset_toggles_btn.clicked.connect(self._reset_pref_toggles)
        tfoot.addWidget(reset_toggles_btn)
        tl_outer.addLayout(tfoot)

        self._sync_toggle_dependencies()
        self.tabs.addTab(toggles_tab, ui_text("商店高亮与提醒开关"))

    def _sync_toggle_dependencies(self):
        hl_on = bool(self.pref_toggles["shop_highlight"].isChecked())
        for k in ("shop_hl_priority", "shop_hl_core", "shop_hl_early"):
            self.pref_toggles[k].setEnabled(hl_on)
        op_on = bool(self.pref_toggles["opener_enabled"].isChecked())
        for k in ("opener_pair", "opener_econ", "opener_holder", "opener_frontline"):
            self.pref_toggles[k].setEnabled(op_on)
        # Keep Tab 1 quick switches in sync with Tab 2
        if self.shop_hl_toggle.isChecked() != hl_on:
            self.shop_hl_toggle.blockSignals(True)
            self.shop_hl_toggle.setChecked(hl_on)
            self.shop_hl_toggle.blockSignals(False)
        snd_on = bool(self.pref_toggles["shop_sound"].isChecked())
        if self.shop_snd_toggle.isChecked() != snd_on:
            self.shop_snd_toggle.blockSignals(True)
            self.shop_snd_toggle.setChecked(snd_on)
            self.shop_snd_toggle.blockSignals(False)
        rec_on = bool(self.pref_toggles["recording_mode"].isChecked())
        if self.rec_mode_toggle.isChecked() != rec_on:
            self.rec_mode_toggle.blockSignals(True)
            self.rec_mode_toggle.setChecked(rec_on)
            self.rec_mode_toggle.blockSignals(False)

    def _on_tab1_shop_toggle(self, key, checked):
        tog = getattr(self, "pref_toggles", {}).get(key)
        if tog is not None and tog.isChecked() != bool(checked):
            tog.blockSignals(True)
            tog.setChecked(bool(checked))
            tog.blockSignals(False)
        self._on_pref_toggled(key, checked)

    def _on_pref_toggled(self, key, checked):
        self.app_ref.set_overlay_pref(key, checked)
        self._sync_toggle_dependencies()

    def _reset_pref_toggles(self):
        self.app_ref.reset_overlay_prefs()
        prefs = getattr(self.app_ref, "overlay_prefs", None) or {}
        for k, tog in self.pref_toggles.items():
            tog.blockSignals(True)
            tog.setChecked(bool(prefs.get(k, False if k in ("shop_sound", "recording_mode") else True)))
            tog.blockSignals(False)
        self._sync_toggle_dependencies()

    def _opacity_changed(self, value):
        self.op_val.setText(f"透明度 {value}%")
        self.app_ref.set_overlay_opacity(value / 100.0)

    def _show_hk_warn(self, message: str):
        if not message:
            self.hk_hint.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            self.hk_hint.setText("已录入新按键，点击「应用快捷键」立即生效。")
        else:
            self.hk_hint.setStyleSheet(f"color: {WARN_HEX}; font-size: 11px; font-weight: 700;")
            self.hk_hint.setText(message)

    def _reset_hotkeys(self):
        self.ql_key_edit.set_hotkey_value(QUICK_LOOKUP_HOTKEY)
        self.cap_key_edit.set_hotkey_value(CAPTURE_HOTKEY)
        self._apply_hotkeys()

    def _apply_hotkeys(self):
        cap = self.cap_key_edit.hotkey_value()
        ql = self.ql_key_edit.hotkey_value()
        try:
            cfg = save_hotkey_config(cap, ql)
            self.app_ref.reload_hotkeys(cfg)
            self.ql_key_edit.set_hotkey_value(cfg["quick_lookup"])
            self.cap_key_edit.set_hotkey_value(cfg["capture"])
            warns = [w for w in (hotkey_conflict_warning(cfg["quick_lookup"]), hotkey_conflict_warning(cfg["capture"])) if w]
            if warns:
                self.hk_hint.setStyleSheet(f"color: {WARN_HEX}; font-size: 11px; font-weight: 700;")
                self.hk_hint.setText(f"✓ 已生效（{cfg['quick_lookup']} / {cfg['capture']}）· 注意：{'；'.join(warns)}")
            else:
                self.hk_hint.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11px; font-weight: 700;")
                self.hk_hint.setText(f"✓ 已生效：小建议悬浮窗 {cfg['quick_lookup']} · 盘面扫描 {cfg['capture']}")
        except ValueError as err:
            self.hk_hint.setStyleSheet(f"color: {WARN_HEX}; font-size: 11px; font-weight: 700;")
            self.hk_hint.setText(str(err))

    def _load_pack(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择赛季数据包", str(DATA / "packs"), "数据包 (catalog.json)")
        if path:
            try:
                self.app_ref.set_catalog(self.app_ref.store.load(Path(path)))
                self.app_ref.new_state()
                self.accept()
            except Exception as err:
                self.app_ref.set_status("数据包无法读取：" + str(err))


class QtWelcomeGuideDialog(QDialog):
    """Concise 4-step first-run checklist to prevent fullscreen/recap-panel/noisy-pool pitfalls."""

    def __init__(self, app_ref=None, *, on_open_calibration=None, on_open_pool=None, parent=None):
        super().__init__(parent)
        self.app_ref = app_ref
        self.on_open_calibration = on_open_calibration
        self.on_open_pool = on_open_pool
        self.setWindowTitle(f"欢迎使用云顶决策助手 · TDE v{APP_VERSION}")
        self.resize(590, 480)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel(f"开局前 30 秒必看（4 步防踩坑） · v{APP_VERSION}")
        title.setFont(qfont(13, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        lay.addWidget(title)

        sub = QLabel("100% 纯本地 2D 截屏识别 · 不读取内存 · 不注入 · 不模拟点击 · 零付费 API")
        sub.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11.5px; font-weight: 700;")
        lay.addWidget(sub)

        steps = [
            (
                "1. 强烈建议先设置常用阵容到「推荐池」",
                "榜单默认包含全赛季上百套阵容，直接开启全量推荐可能会过于杂乱；点击顶部「推荐池」挑选几套你顺手的常用阵容，盘面方向与装备建议会精准很多。",
            ),
            (
                "2. 游戏画面请设为「无边框窗口化」",
                "独占全屏会遮挡所有游戏内悬浮窗；如果是 16:10 笔记本、2K/4K 缩放或发现底部商店框略偏，可随时点击「设置 → 画面坐标校准与自检」微调对齐。",
            ),
            (
                "3. 对局中保持展开右侧「伤害统计栏」",
                "助手通过识别右侧伤害统计面板获取你场上的英雄名单与星级（无需读内存）；展开后锁阵成型进度、1~3 阶段打工隐藏与「已二星核心卡自动停亮」才会生效。",
            ),
            (
                "4. 记住两个顺手快捷键（可在设置自由更换）",
                "默认 F7 随时显/隐小建议悬浮窗，F8 立即扫描盘面；1-1~1-3 每 3 秒快扫并追踪备战席凑对子，2-1 起每 5 秒静默巡检。如需用 OBS 录屏演示，在「设置」开启「录屏演示模式」即可。",
            ),
        ]
        for head, body in steps:
            card = GlassCard(radius=10, clickable=False)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 9, 12, 9)
            cl.setSpacing(3)
            hl = QLabel(head)
            hl.setFont(qfont(10, True))
            hl.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            cl.addWidget(hl)
            bl = QLabel(body)
            bl.setWordWrap(True)
            bl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
            cl.addWidget(bl)
            lay.addWidget(card)

        lay.addStretch(1)
        brow = QHBoxLayout()
        brow.setSpacing(8)
        if on_open_pool:
            pool_btn = QPushButton("立即配置推荐池")
            pool_btn.setProperty("variant", "gold")
            pool_btn.clicked.connect(self._open_pool)
            brow.addWidget(pool_btn)
        if on_open_calibration:
            cal_btn = QPushButton("前往画面坐标校准")
            cal_btn.setProperty("variant", "ghost")
            cal_btn.clicked.connect(self._open_cal)
            brow.addWidget(cal_btn)
        fb_btn = QPushButton("GitHub 主页 / 反馈")
        fb_btn.setProperty("variant", "ghost")
        fb_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(RELEASES_URL)))
        brow.addWidget(fb_btn)
        brow.addStretch(1)
        ok_btn = QPushButton("我知道了，开始使用")
        ok_btn.setProperty("variant", "primary")
        ok_btn.clicked.connect(self.accept)
        brow.addWidget(ok_btn)
        lay.addLayout(brow)

    def _open_pool(self):
        self.accept()
        if self.on_open_pool:
            self.on_open_pool()

    def _open_cal(self):
        self.accept()
        if self.on_open_calibration:
            self.on_open_calibration()


class QtDiagnosticsDialog(QDialog):
    """Diagnostics log viewer, export, and GitHub feedback shortcut."""

    def __init__(self, app_ref, parent=None):
        super().__init__(parent)
        self.app_ref = app_ref
        self.setWindowTitle(f"调试日志与问题反馈 · TDE v{APP_VERSION}")
        self.resize(580, 355)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        ver = QLabel(f"当前版本：TDE v{APP_VERSION} · 100% 纯本地 2D 视觉合规")
        ver.setFont(qfont(10, True))
        ver.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        lay.addWidget(ver)

        desc = QLabel("日志记录盘面识别耗时、HUD 原始读数、快捷键与榜单更新事件（不含密钥）。遇到识别偏差或想提新功能，可导出日志后直接去 GitHub 提交反馈。")
        desc.setWordWrap(True)
        desc.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 12px;")
        lay.addWidget(desc)

        recorder = debug.get_log()
        self.save_img = PillToggle("保存采集画面用于排错（最多 30 张 / 60MB）")
        self.save_img.setChecked(bool(recorder and recorder.save_images))
        self.save_img.toggled.connect(self._toggle_images)
        lay.addWidget(self.save_img)

        path_lbl = QLabel("日志目录：" + str(DATA / "logs"))
        path_lbl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        lay.addWidget(path_lbl)

        brow = QHBoxLayout()
        exp1 = QPushButton("导出文字日志 (.zip)")
        exp1.setProperty("variant", "primary")
        exp1.clicked.connect(lambda: self._export(False))
        brow.addWidget(exp1)
        exp2 = QPushButton("导出日志与已保存截图 (.zip)")
        exp2.clicked.connect(lambda: self._export(True))
        brow.addWidget(exp2)
        brow.addStretch(1)
        lay.addLayout(brow)

        frow = QHBoxLayout()
        fb_btn = QPushButton("前往 GitHub 提交反馈 / 提建议")
        fb_btn.setProperty("variant", "gold")
        fb_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(ISSUES_URL)))
        frow.addWidget(fb_btn)
        rel_btn = QPushButton("检查 Releases 新版本")
        rel_btn.setProperty("variant", "ghost")
        rel_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(RELEASES_URL)))
        frow.addWidget(rel_btn)
        if hasattr(app_ref, "show_welcome_guide"):
            guide_btn = QPushButton("查看新手 3 步指引")
            guide_btn.setProperty("variant", "ghost")
            guide_btn.clicked.connect(lambda: (self.accept(), app_ref.show_welcome_guide(force=True)))
            frow.addWidget(guide_btn)
        frow.addStretch(1)
        lay.addLayout(frow)
        lay.addStretch(1)

    def _toggle_images(self, checked):
        recorder = debug.get_log()
        if recorder:
            recorder.save_images = bool(checked)
            atomic_json(DATA / "debug_settings.json", {"save_images": recorder.save_images})

    def _export(self, include_images):
        recorder = debug.get_log()
        if not recorder:
            return
        name, _ = QFileDialog.getSaveFileName(
            self, "保存调试包",
            str(DATA / f"tft-debug-{datetime.now():%Y%m%d-%H%M%S}.zip"),
            "调试包 (*.zip)",
        )
        if name:
            recorder.export(Path(name), self.app_ref.diagnostic_context(), include_images)
            self.app_ref.set_status("调试包已保存。")
            self.accept()


class EconomyChartWidget(QWidget):
    """QPainter obsidian-glass economy (gold) & level curve across match snapshots."""

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self.entries = list(entries or [])
        self.setMinimumHeight(185)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        bg = QRectF(0.5, 0.5, w - 1, h - 1)
        path = QPainterPath()
        path.addRoundedRect(bg, 11, 11)
        painter.fillPath(path, QColor(255, 255, 255, 10))
        painter.setPen(QPen(QColor(229, 197, 122, 55), 1.0))
        painter.drawPath(path)

        pts = [e for e in self.entries if isinstance(e.get("gold"), int) or isinstance(e.get("level"), int)]
        if len(pts) < 2:
            painter.setPen(QColor(MUTED_HEX))
            painter.setFont(qfont(10))
            painter.drawText(bg, Qt.AlignmentFlag.AlignCenter, "至少记录 2 个阶段节点后自动绘制金币与等级曲线")
            painter.end()
            return

        left, top, right, bottom = 40.0, 22.0, w - 34.0, h - 28.0
        cw, ch = max(1.0, right - left), max(1.0, bottom - top)
        max_gold = max(60, max((e["gold"] for e in pts if isinstance(e.get("gold"), int)), default=50))

        # Horizontal grid lines (0, 50, max)
        for val in (0, 50, max_gold):
            y = bottom - (val / max_gold) * ch
            painter.setPen(QPen(QColor(255, 255, 255, 22 if val != 50 else 55), 1.0, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(left, y), QPointF(right, y))
            painter.setPen(QColor(GOLD_HEX if val == 50 else MUTED_HEX))
            painter.setFont(qfont(8))
            painter.drawText(QRectF(4, y - 7, 32, 14), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{val}金")

        n = len(pts)
        gold_poly = []
        lvl_poly = []
        for i, entry in enumerate(pts):
            x = left + (i / max(1, n - 1)) * cw
            if isinstance(entry.get("gold"), int):
                gy = bottom - (entry["gold"] / max_gold) * ch
                gold_poly.append((x, gy, entry["gold"]))
            if isinstance(entry.get("level"), int):
                ly = bottom - (min(10, entry["level"]) / 10.0) * ch
                lvl_poly.append((x, ly, entry["level"]))
            if i == 0 or i == n - 1 or (n <= 8) or (i % max(1, n // 6) == 0):
                painter.setPen(QColor(MUTED_HEX))
                painter.setFont(qfont(8))
                painter.drawText(QRectF(x - 20, bottom + 6, 40, 14), Qt.AlignmentFlag.AlignCenter, str(entry["stage"]))

        # Level line (emerald)
        if len(lvl_poly) >= 2:
            painter.setPen(QPen(QColor(SUCCESS_HEX), 2.0))
            for i in range(len(lvl_poly) - 1):
                painter.drawLine(QPointF(lvl_poly[i][0], lvl_poly[i][1]), QPointF(lvl_poly[i + 1][0], lvl_poly[i + 1][1]))
        # Gold line (champagne gold)
        if len(gold_poly) >= 2:
            painter.setPen(QPen(QColor(GOLD_BRIGHT_HEX), 2.4))
            for i in range(len(gold_poly) - 1):
                painter.drawLine(QPointF(gold_poly[i][0], gold_poly[i][1]), QPointF(gold_poly[i + 1][0], gold_poly[i + 1][1]))
            painter.setBrush(QColor(GOLD_BRIGHT_HEX))
            for x, y, _ in gold_poly:
                painter.drawEllipse(QPointF(x, y), 3.0, 3.0)

        # Legend
        painter.setFont(qfont(8, True))
        painter.setPen(QColor(GOLD_BRIGHT_HEX))
        painter.drawText(QRectF(left, 4, 100, 14), Qt.AlignmentFlag.AlignLeft, "● 金币曲线")
        painter.setPen(QColor(SUCCESS_HEX))
        painter.drawText(QRectF(left + 78, 4, 100, 14), Qt.AlignmentFlag.AlignLeft, "● 等级曲线")
        painter.end()


class QtTimelineDialog(QDialog):
    """Lightweight local match review timeline (zero API)."""

    def __init__(self, timeline, parent=None):
        super().__init__(parent)
        self.setWindowTitle("本局复盘时间线")
        self.resize(780, 620)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        summary = timeline.summary()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        # Summary tiles
        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        stats = [
            ("记录节点", str(summary["count"])),
            ("最高金币", f"{summary['max_gold']} 金" if summary["max_gold"] is not None else "—"),
            ("最高等级", f"{summary['max_level']} 级" if summary["max_level"] is not None else "—"),
            ("方向/锁阵切换", str(len(summary["pivots"]))),
        ]
        for idx, (label, val) in enumerate(stats):
            card = GlassCard(radius=10, active=(idx == 0), clickable=False)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)
            v = QLabel(val)
            v.setAlignment(Qt.AlignmentFlag.AlignCenter)
            v.setFont(qfont(13, True))
            v.setStyleSheet(f"color: {GOLD_BRIGHT_HEX if idx < 2 else FG_HEX};")
            l = QLabel(label)
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            l.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            cl.addWidget(v)
            cl.addWidget(l)
            tiles.addWidget(card, 1)
        lay.addLayout(tiles)

        # Economy & Level Curve
        lay.addWidget(EconomyChartWidget(summary["entries"]))

        # Pivots strip
        if summary["pivots"]:
            pcard = GlassCard(radius=10, clickable=False)
            pl = QVBoxLayout(pcard)
            pl.setContentsMargins(12, 8, 12, 8)
            pt = QLabel("本局阵容路线演变")
            pt.setFont(qfont(10, True))
            pt.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
            pl.addWidget(pt)
            chain = "  →  ".join(
                f"{p['stage']} {'★' if p['locked'] else ''}{p['comp']}" for p in summary["pivots"][-6:]
            )
            cl = QLabel(chain)
            cl.setWordWrap(True)
            cl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 12px;")
            pl.addWidget(cl)
            lay.addWidget(pcard)

        # Stage-by-stage detail list
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("timelineInner")
        inner.setStyleSheet("#timelineInner { background: transparent; }")
        sl = QVBoxLayout(inner)
        sl.setContentsMargins(0, 0, 6, 0)
        sl.setSpacing(6)
        if not summary["entries"]:
            empty = QLabel("本局暂无扫描记录。开启「自动巡检(5s)」或按盘面扫描快捷键后，将自动记录每阶段经济与转阵节点。")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 36px 12px; font-size: 12px;")
            sl.addWidget(empty)
        else:
            for entry in reversed(summary["entries"]):
                card = GlassCard(radius=9, active=bool(entry["target_comp"]), clickable=False)
                el = QVBoxLayout(card)
                el.setContentsMargins(10, 7, 10, 7)
                el.setSpacing(3)
                top = QHBoxLayout()
                gold_s = f"{entry['gold']}金" if entry["gold"] is not None else "?金"
                lvl_s = f"{entry['level']}级" if entry["level"] is not None else "?级"
                head = QLabel(f"{entry['stage']}  ·  {lvl_s}  ·  {gold_s}")
                head.setFont(qfont(10, True))
                head.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
                top.addWidget(head)
                focus = ("★ 锁阵：" + entry["target_comp"]) if entry["target_comp"] else ("推荐：" + (entry["top_comp"] or "过渡"))
                top.addWidget(pill_badge(focus))
                top.addStretch(1)
                tm = QLabel(entry["time"])
                tm.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10px;")
                top.addWidget(tm)
                el.addLayout(top)
                meta_parts = []
                if entry["traits"]:
                    meta_parts.append("羁绊：" + " / ".join(entry["traits"]))
                if entry["equipped"]:
                    meta_parts.append("装备：" + "、".join(entry["equipped"]))
                if entry["augments"]:
                    meta_parts.append("海克斯：" + " / ".join(entry["augments"]))
                if meta_parts:
                    ml = QLabel("   |   ".join(meta_parts))
                    ml.setWordWrap(True)
                    ml.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11px;")
                    el.addWidget(ml)
                sl.addWidget(card)
        sl.addStretch(1)
        scroll.setWidget(inner)
        lay.addWidget(scroll, 1)


class QtCompPoolDialog(QDialog):
    """Curate the user's personal recommendation pool (MetaTFT & TFT Academy) with one-click presets."""

    def __init__(self, catalog, pool_state, *, initial_source="metatft", on_save=None, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.on_save = on_save
        self.icon_cache = QtIconCache()
        self.icon_cache.sync(catalog)

        self.enabled = bool((pool_state or {}).get("enabled", False))
        self.selected = {
            "metatft": set(str(x) for x in ((pool_state or {}).get("metatft") or []) if x),
            "academy": set(str(x) for x in ((pool_state or {}).get("academy") or []) if x),
            "custom": set(str(x) for x in ((pool_state or {}).get("custom") or []) if x),
        }
        self.libraries = {}
        for src in ("metatft", "academy", "custom"):
            try:
                lib = CompLibrary(catalog, src)
                if lib.comps or src == "custom":
                    self.libraries[src] = lib
            except Exception:
                pass
        self.current_source = initial_source if initial_source in self.libraries else next(iter(self.libraries), "metatft")
        self.only_selected = False
        self._row_widgets = {}

        self.setWindowTitle("自定义推荐池 · TDE")
        self.resize(780, 660)
        self.setMinimumSize(640, 520)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        # Header + master switch
        top = QHBoxLayout()
        top.setSpacing(10)
        title = QLabel("自定义推荐池（自由调整盘面推荐范围）")
        title.setFont(qfont(13, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(title)
        top.addStretch(1)
        self.enable_toggle = PillToggle("仅从我的推荐池推荐")
        self.enable_toggle.setChecked(self.enabled)
        self.enable_toggle.toggled.connect(self._on_enable_toggled)
        top.addWidget(self.enable_toggle)
        lay.addLayout(top)

        hint = QLabel("开启后，盘面自动推荐、悬浮窗 Top 3 与万能抢血装均只从你勾选的阵容池里计算；设置跨对局自动保存，不影响快查浏览。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        lay.addWidget(hint)

        # Source switcher + search + only-selected filter
        ctrl = QHBoxLayout()
        ctrl.setSpacing(8)
        self.source_switch = SegmentedSwitch(
            {"metatft": "MetaTFT 统计", "academy": "TFT Academy 专家", "custom": "我的自建"},
            self.current_source,
        )
        self.source_switch.set_enabled_keys(list(self.libraries.keys()))
        self.source_switch.changed.connect(self._on_source_changed)
        ctrl.addWidget(self.source_switch)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索阵容名、英雄或羁绊…")
        self.search_input.textChanged.connect(lambda _: self._render_rows())
        ctrl.addWidget(self.search_input, 1)

        self.only_sel_toggle = PillToggle("仅看已选")
        self.only_sel_toggle.toggled.connect(self._on_only_selected)
        ctrl.addWidget(self.only_sel_toggle)
        lay.addLayout(ctrl)

        # One-click presets row
        self.preset_row = QHBoxLayout()
        self.preset_row.setSpacing(6)
        lay.addLayout(self.preset_row)

        # Scrollable comp checklist
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.list_host = QWidget()
        self.list_host.setObjectName("poolListHost")
        self.list_host.setStyleSheet("#poolListHost { background: transparent; }")
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(0, 0, 6, 0)
        self.list_layout.setSpacing(6)
        self.scroll.setWidget(self.list_host)
        lay.addWidget(self.scroll, 1)

        # Footer summary + Save/Cancel
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        foot.addWidget(self.summary_label, 1)

        cancel_btn = QPushButton("取消")
        cancel_btn.setProperty("variant", "ghost")
        cancel_btn.clicked.connect(self.reject)
        foot.addWidget(cancel_btn)

        save_btn = QPushButton("保存并生效")
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save_and_close)
        foot.addWidget(save_btn)
        lay.addLayout(foot)

        self._rebuild_presets()
        self._render_rows()
        self._refresh_summary()

    def _on_enable_toggled(self, checked):
        self.enabled = bool(checked)
        self._refresh_summary()

    def _on_source_changed(self, src):
        if src in self.libraries:
            self.current_source = src
            self._rebuild_presets()
            self._render_rows()
            self._refresh_summary()

    def _on_only_selected(self, checked):
        self.only_selected = bool(checked)
        self._render_rows()

    def _rebuild_presets(self):
        _clear_layout(self.preset_row)
        lbl = QLabel("快捷建池：")
        lbl.setStyleSheet(f"color: {GOLD_HEX}; font-size: 11px; font-weight: 700;")
        self.preset_row.addWidget(lbl)
        if self.current_source == "metatft":
            presets = [
                ("吃鸡前 10", lambda: self._apply_preset("win", 10)),
                ("前四前 10", lambda: self._apply_preset("top4", 10)),
                ("稳上分前 10", lambda: self._apply_preset("placement", 10)),
                ("全选当前", self._select_all_visible),
                ("清空当前", self._clear_current_source),
            ]
        elif self.current_source == "academy":
            presets = [
                ("专家 S / A 级", self._apply_academy_sa),
                ("全选当前", self._select_all_visible),
                ("清空当前", self._clear_current_source),
            ]
        else:
            presets = [
                ("全选我的自建", self._select_all_visible),
                ("清空当前", self._clear_current_source),
            ]
        for text, cb in presets:
            b = QPushButton(text)
            b.setProperty("variant", "ghost" if "清空" in text else "gold")
            b.clicked.connect(cb)
            self.preset_row.addWidget(b)
        self.preset_row.addStretch(1)

    def _apply_preset(self, goal, limit):
        lib = self.libraries.get("metatft")
        if not lib:
            return
        rows = lib.entries(goal, "", False, limit=limit)
        self.selected["metatft"] = {str(e["id"]) for e in rows}
        self._auto_enable()
        self._render_rows()
        self._refresh_summary()

    def _apply_academy_sa(self):
        lib = self.libraries.get("academy")
        if not lib:
            return
        rows = lib.entries("win", "", True, limit=None)
        self.selected["academy"] = {str(e["id"]) for e in rows if str(e.get("tier") or "").upper() in ("S", "A")}
        self._auto_enable()
        self._render_rows()
        self._refresh_summary()

    def _select_all_visible(self):
        lib = self.libraries.get(self.current_source)
        if not lib:
            return
        query = self.search_input.text().strip()
        rows = lib.entries("win", query, True, limit=None)
        self.selected[self.current_source].update(str(e["id"]) for e in rows)
        self._auto_enable()
        self._render_rows()
        self._refresh_summary()

    def _clear_current_source(self):
        self.selected[self.current_source].clear()
        self._render_rows()
        self._refresh_summary()

    def _auto_enable(self):
        if not self.enabled and (self.selected["metatft"] or self.selected["academy"] or self.selected["custom"]):
            self.enabled = True
            self.enable_toggle.blockSignals(True)
            self.enable_toggle.setChecked(True)
            self.enable_toggle.blockSignals(False)

    def _toggle_comp(self, cid):
        bucket = self.selected[self.current_source]
        if cid in bucket:
            bucket.remove(cid)
            checked = False
        else:
            bucket.add(cid)
            checked = True
            self._auto_enable()
        if self.only_selected and not checked:
            self._render_rows()
        else:
            pair = self._row_widgets.get(cid)
            if pair:
                card, mark = pair
                card.set_active(checked)
                self._style_mark(mark, checked)
        self._refresh_summary()

    @staticmethod
    def _style_mark(mark_lbl, checked):
        mark_lbl.setText("✓" if checked else "")
        if checked:
            mark_lbl.setStyleSheet(
                f"background: {GOLD_BRIGHT_HEX}; color: #101218; border: 1px solid {GOLD_BRIGHT_HEX}; "
                "border-radius: 5px; font-size: 12px; font-weight: 800;"
            )
        else:
            mark_lbl.setStyleSheet(
                "background: rgba(255,255,255,0.05); color: transparent; "
                "border: 1px solid rgba(229,197,122,0.32); border-radius: 5px;"
            )

    def _render_rows(self):
        _clear_layout(self.list_layout)
        self._row_widgets = {}
        lib = self.libraries.get(self.current_source)
        if not lib:
            empty = QLabel("当前数据源暂无可用阵容。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 32px; font-size: 12px;")
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return

        query = self.search_input.text().strip()
        rows = lib.entries("win", query, True, limit=None)
        bucket = self.selected[self.current_source]
        if self.only_selected:
            rows = [e for e in rows if str(e["id"]) in bucket]

        if not rows:
            if self.current_source == "custom" and not query and not self.only_selected:
                msg = "暂未创建自建阵容，可先在主界面点击「自建阵容」保存后再回来勾选加入推荐池。"
            elif self.only_selected:
                msg = "当前筛选下暂无已选阵容，可取消「仅看已选」或点击上方快捷建池。"
            else:
                msg = "没有匹配的阵容。"
            empty = QLabel(msg)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet(f"color: {MUTED_HEX}; padding: 36px; font-size: 12px;")
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return

        is_academy = self.current_source == "academy"
        is_custom = self.current_source == "custom"
        for entry in rows:
            cid = str(entry["id"])
            checked = cid in bucket
            card = GlassCard(radius=10, active=checked, clickable=True)
            rl = QHBoxLayout(card)
            rl.setContentsMargins(10, 7, 10, 7)
            rl.setSpacing(8)

            mark = QLabel()
            mark.setFixedSize(20, 20)
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._style_mark(mark, checked)
            rl.addWidget(mark)

            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            trow = QHBoxLayout()
            trow.setSpacing(6)
            nm = QLabel(entry["name"])
            nm.setFont(qfont(10, True))
            nm.setStyleSheet(f"color: {FG_HEX};")
            trow.addWidget(nm)
            if entry.get("pace_badge"):
                trow.addWidget(pill_badge(entry["pace_badge"]))
            spec = entry.get("special_condition")
            if spec:
                trow.addWidget(pill_badge(spec["badge"], color=WARN_HEX, bg="rgba(244,184,96,0.14)", border="rgba(244,184,96,0.40)"))
            trow.addStretch(1)
            info_col.addLayout(trow)

            if is_custom:
                pace = entry.get("pace_badge") or "灵活运营"
                u_cnt = len(entry.get("units") or [])
                meta_txt = f"我的自建阵容  ·  {pace}  ·  棋子 {u_cnt} 名（勾选后随榜单一起参与盘面推荐）"
            elif is_academy:
                tier = entry.get("tier") or "?"
                meta_txt = f"专家评级 {tier}级" + (f" · {entry['chinese_subtitle']}" if entry.get("chinese_subtitle") else "")
            else:
                st = entry.get("stats") or {}
                win = f"{st['win']:.1%}" if isinstance(st.get("win"), (int, float)) else "—"
                top4 = f"{st['top4']:.1%}" if isinstance(st.get("top4"), (int, float)) else "—"
                avg = f"{st['avg']:.2f}" if isinstance(st.get("avg"), (int, float)) else "—"
                meta_txt = f"吃鸡 {win}  ·  前四 {top4}  ·  均名 {avg}"
            ml = QLabel(meta_txt)
            ml.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
            info_col.addWidget(ml)
            rl.addLayout(info_col, 1)

            # Compact key portraits (4 units)
            for u in (entry.get("units") or [])[:4]:
                rl.addWidget(ChampionPortrait(u, self.icon_cache, size=30, show_name=False))

            card.clicked.connect(lambda c=cid: self._toggle_comp(c))
            self._row_widgets[cid] = (card, mark)
            self.list_layout.addWidget(card)
        self.list_layout.addStretch(1)

    def _refresh_summary(self):
        mt_cnt = len(self.selected["metatft"])
        ac_cnt = len(self.selected["academy"])
        cu_cnt = len(self.selected["custom"])
        cur_cnt = len(self.selected[self.current_source])
        total_active = (cur_cnt + cu_cnt) if self.current_source != "custom" else cu_cnt
        counts_txt = f"MetaTFT {mt_cnt} 套 · 专家榜 {ac_cnt} 套 · 我的自建 {cu_cnt} 套"
        if not self.enabled:
            self.summary_label.setText(f"当前模式：全量推荐池（已暂存 {counts_txt}，开启右上开关即生效）")
            self.summary_label.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11.5px;")
        elif total_active == 0:
            self.summary_label.setText(f"已开启自定义池（{counts_txt}）· 当前数据源未勾选，将暂时回退全量池")
            self.summary_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px; font-weight: 600;")
        else:
            self.summary_label.setText(f"◆ 自定义推荐池生效中：{counts_txt}")
            self.summary_label.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11.5px; font-weight: 700;")

    def result_pool(self):
        return {
            "enabled": bool(self.enabled),
            "season": self.catalog.season if self.catalog else None,
            "metatft": sorted(self.selected["metatft"]),
            "academy": sorted(self.selected["academy"]),
            "custom": sorted(self.selected["custom"]),
        }

    def _save_and_close(self):
        if self.on_save:
            self.on_save(self.result_pool())
        self.accept()


def load_local_changelog() -> list[dict]:
    """Load bundled offline release changelog from tft_assistant/assets/changelog.json."""
    from ..data import ASSETS

    path = ASSETS / "changelog.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
    except Exception:
        return []


class QtChangelogDialog(QDialog):
    """Offline-accessible in-app release changelog viewer so non-GitHub users can read every update."""

    def __init__(self, *, on_check_update=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"版本更新日志 — TDE v{APP_VERSION}")
        self.resize(620, 520)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        top = QHBoxLayout()
        title = QLabel(f"TDE 版本更新日志（当前 v{APP_VERSION}）")
        title.setFont(qfont(14, True))
        title.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        top.addWidget(title)
        top.addStretch(1)
        sub = QLabel("本地内置 · 无需访问 GitHub")
        sub.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        top.addWidget(sub)
        root.addLayout(top)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        vlay = QVBoxLayout(host)
        vlay.setContentsMargins(0, 0, 6, 0)
        vlay.setSpacing(10)

        entries = load_local_changelog()
        if not entries:
            empty = QLabel("暂无内置更新日志。")
            empty.setStyleSheet(f"color: {MUTED_HEX}; font-size: 12px;")
            vlay.addWidget(empty)
        else:
            for idx, entry in enumerate(entries):
                ver = str(entry.get("version") or "").strip()
                dt = str(entry.get("date") or "").strip()
                heading = str(entry.get("title") or "").strip()
                items = entry.get("items") or []

                card = GlassCard(radius=12, clickable=False)
                cl = QVBoxLayout(card)
                cl.setContentsMargins(14, 12, 14, 12)
                cl.setSpacing(6)

                hrow = QHBoxLayout()
                hrow.setSpacing(8)
                is_cur = (ver == APP_VERSION) or (idx == 0 and not any(e.get("version") == APP_VERSION for e in entries))
                badge_txt = f"v{ver} · 当前" if ver == APP_VERSION else f"v{ver}"
                hrow.addWidget(pill_badge(badge_txt, GOLD_BRIGHT_HEX if is_cur else FG_SOFT_HEX))
                if heading:
                    hl = QLabel(heading)
                    hl.setFont(qfont(11, True))
                    hl.setStyleSheet(f"color: {FG_HEX};")
                    hl.setWordWrap(True)
                    hrow.addWidget(hl, 1)
                else:
                    hrow.addStretch(1)
                if dt:
                    dl = QLabel(dt)
                    dl.setStyleSheet(f"color: {MUTED_HEX}; font-size: 10.5px;")
                    hrow.addWidget(dl)
                cl.addLayout(hrow)

                for line in items:
                    lbl = QLabel(f"• {line}")
                    lbl.setWordWrap(True)
                    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    lbl.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px; line-height: 1.45;")
                    cl.addWidget(lbl)
                vlay.addWidget(card)

        vlay.addStretch(1)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        if on_check_update:
            chk_btn = QPushButton("检查软件更新")
            chk_btn.setProperty("variant", "gold")
            chk_btn.clicked.connect(lambda: (self.accept(), on_check_update()))
            footer.addWidget(chk_btn)
        footer.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.setProperty("variant", "ghost")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)


class QtUpdateDialog(QDialog):
    """One-click online software updater dialog with mirror fallback and safe in-place upgrade."""

    def __init__(
        self,
        release_info: dict | None = None,
        *,
        on_apply_and_quit=None,
        parent=None,
    ):
        super().__init__(parent)
        import queue as _queue
        import threading as _threading
        self._queue = _queue.Queue()
        self._cancel_event = _threading.Event()
        self._worker_thread = None
        self._release_info = dict(release_info) if isinstance(release_info, dict) else None
        self._on_apply_and_quit = on_apply_and_quit
        self._busy = False

        self.setWindowTitle(f"软件更新 · TDE v{APP_VERSION}")
        self.resize(560, 420)
        self.setStyleSheet(f"QDialog {{ background-color: {BG_HEX}; }}")
        apply_dark_titlebar(self)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)

        # Header card
        hcard = GlassCard(radius=12, active=True, clickable=False)
        hl = QVBoxLayout(hcard)
        hl.setContentsMargins(14, 12, 14, 12)
        hl.setSpacing(6)
        self.title_label = QLabel("正在检查最新版本...")
        self.title_label.setFont(qfont(13, True))
        self.title_label.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        hl.addWidget(self.title_label)

        self.meta_label = QLabel(f"当前版本：v{APP_VERSION}")
        self.meta_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        hl.addWidget(self.meta_label)
        outer.addWidget(hcard)

        # Release notes box
        ncard = GlassCard(radius=12, clickable=False)
        nl = QVBoxLayout(ncard)
        nl.setContentsMargins(14, 10, 14, 10)
        nl.setSpacing(6)
        nhdr = QLabel("更新说明")
        nhdr.setFont(qfont(10, True))
        nhdr.setStyleSheet(f"color: {GOLD_BRIGHT_HEX};")
        nl.addWidget(nhdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(130)
        self.notes_label = QLabel("正在获取最新发行说明...")
        self.notes_label.setWordWrap(True)
        self.notes_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.notes_label.setStyleSheet(f"color: {FG_HEX}; font-size: 12px; padding: 4px 2px;")
        scroll.setWidget(self.notes_label)
        nl.addWidget(scroll, 1)

        keep_tip = QLabel("提示：一键更新会自动保留您的设置、自建阵容、推荐池与校准数据。")
        keep_tip.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11px;")
        nl.addWidget(keep_tip)
        outer.addWidget(ncard, 1)

        # Progress bar + status
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedHeight(20)
        self.progress_bar.setStyleSheet(
            "QProgressBar { background: rgba(255,255,255,0.06); border: 1px solid rgba(229,197,122,0.35); "
            "border-radius: 6px; color: #f4f5f8; font-size: 11px; text-align: center; } "
            "QProgressBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #c8a24a, stop:1 #f2cf7e); border-radius: 5px; }"
        )
        self.progress_bar.hide()
        outer.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        outer.addWidget(self.status_label)

        # Action row
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.open_page_btn = QPushButton("浏览器打开下载页")
        self.open_page_btn.setProperty("variant", "ghost")
        self.open_page_btn.clicked.connect(self._open_fallback_page)
        foot.addWidget(self.open_page_btn)

        self.recheck_btn = QPushButton("重新检查")
        self.recheck_btn.setProperty("variant", "ghost")
        self.recheck_btn.clicked.connect(self._start_check)
        foot.addWidget(self.recheck_btn)

        foot.addStretch(1)

        self.cancel_btn = QPushButton("稍后")
        self.cancel_btn.setProperty("variant", "ghost")
        self.cancel_btn.clicked.connect(self._handle_cancel)
        foot.addWidget(self.cancel_btn)

        self.install_btn = QPushButton("立即一键更新")
        self.install_btn.setProperty("variant", "gold")
        self.install_btn.setEnabled(False)
        self.install_btn.clicked.connect(self._start_download)
        foot.addWidget(self.install_btn)
        outer.addLayout(foot)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(80)
        self._poll_timer.timeout.connect(self._drain_events)
        self._poll_timer.start()

        if self._release_info:
            self._render_release_info(self._release_info)
        else:
            self._start_check()

    def _start_check(self):
        if self._busy:
            return
        import threading as _threading
        from ..updater import fetch_latest_release_info

        self._busy = True
        self.install_btn.setEnabled(False)
        self.recheck_btn.setEnabled(False)
        self.title_label.setText("正在检查最新版本...")
        self.status_label.setStyleSheet(f"color: {FG_SOFT_HEX}; font-size: 11.5px;")
        self.status_label.setText("正在连接 GitHub Releases 与国内高速节点...")

        def run():
            try:
                info = fetch_latest_release_info(timeout=5.0, allow_same=True)
                self._queue.put(("checked", info))
            except Exception as exc:
                self._queue.put(("check_error", str(exc)))

        self._worker_thread = _threading.Thread(target=run, name="updater.check", daemon=True)
        self._worker_thread.start()

    def _render_release_info(self, info: dict | None):
        from ..updater import (
            UpdateError,
            build_download_candidates,
            current_install_dir,
            is_frozen_portable,
            select_download_plan,
        )

        self._release_info = info
        if not info:
            self.title_label.setText("暂无法连接到更新服务器")
            self.meta_label.setText(f"当前版本：v{APP_VERSION}")
            self.notes_label.setText("请检查网络连接，或点击左下角「浏览器打开下载页」手动查看最新版本。")
            self.status_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px;")
            self.status_label.setText("检查失败，请稍后重试。")
            self.install_btn.setEnabled(False)
            return

        tag = str(info.get("tag") or "")
        is_newer = bool(info.get("is_newer"))
        plan_error = ""
        try:
            plan = select_download_plan(info, current_install_dir() if is_frozen_portable() else None)
        except UpdateError as exc:
            plan_error = str(exc)
            plan = {"kind": "invalid", "patch_mode": False, "info": info, "size": int(info.get("size") or 0)}
        size_b = int(plan.get("size") or info.get("size") or 0)
        if plan.get("patch_mode") and size_b > 0:
            size_txt = f" · 极速增量包约 {size_b / (1024 * 1024):.1f} MB"
        elif size_b > 0:
            size_txt = f" · 压缩包约 {size_b / (1024 * 1024):.1f} MB"
        else:
            size_txt = ""
        if info.get("pan_url"):
            self.open_page_btn.setText("打开网盘 / 发布页")
        else:
            self.open_page_btn.setText("浏览器打开下载页")

        if is_newer:
            self.title_label.setText(f"发现新版本 {tag}")
            self.meta_label.setText(f"当前 v{APP_VERSION}  →  最新 {tag}{size_txt}")
        else:
            self.title_label.setText(f"当前已是最新版本 (v{APP_VERSION})")
            self.meta_label.setText(f"云端最新版本：{tag or f'v{APP_VERSION}'}{size_txt}")

        notes = str(info.get("notes") or "").strip() or "包含最新功能优化与问题修复。"
        self.notes_label.setText(notes)

        has_dl = False
        try:
            has_dl = bool(build_download_candidates(plan["info"]) or build_download_candidates(info))
        except UpdateError as exc:
            plan_error = plan_error or str(exc)
            has_dl = False
        if not is_newer:
            self.install_btn.setEnabled(False)
            self.status_label.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11.5px;")
            self.status_label.setText("您的软件已追上最新进度，无需更新。")
        elif not is_frozen_portable():
            self.install_btn.setEnabled(False)
            self.status_label.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11.5px;")
            self.status_label.setText("当前为源码开发运行模式，请使用 git pull 更新，或打开下载页获取便携版。")
        elif plan_error:
            self.install_btn.setEnabled(False)
            self.status_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px;")
            self.status_label.setText(plan_error)
        elif not has_dl:
            self.install_btn.setEnabled(False)
            self.status_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px;")
            self.status_label.setText("该版本暂未挂载便携版压缩包，请点击左下角打开下载页。")
        else:
            self.install_btn.setEnabled(True)
            self.status_label.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11.5px;")
            if plan.get("patch_mode"):
                self.status_label.setText("已匹配轻量增量更新包（自动竞速多节点，预计数秒即可完成升级重启）。")
            else:
                self.status_label.setText("已就绪：点击「立即一键更新」将自动竞速选最快节点并原地升级重启。")

    def _start_download(self):
        if self._busy or not self._release_info:
            return
        import tempfile as _tempfile
        import threading as _threading
        from ..updater import (
            UpdateCancelledError,
            UpdateError,
            UpdateIntegrityError,
            UpdateNetworkError,
            current_install_dir,
            download_release_zip,
            select_download_plan,
            stage_and_build_updater_script,
        )

        self._busy = True
        self._cancel_event.clear()
        self.install_btn.setEnabled(False)
        self.recheck_btn.setEnabled(False)
        self.cancel_btn.setText("取消下载")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.status_label.setStyleSheet(f"color: {GOLD_BRIGHT_HEX}; font-size: 11.5px;")
        self.status_label.setText("正在并发测速选择最快节点...")

        info = dict(self._release_info)
        install_dir = current_install_dir()
        try:
            plan = select_download_plan(info, install_dir)
        except UpdateError as exc:
            self._busy = False
            self.install_btn.setEnabled(False)
            self.recheck_btn.setEnabled(True)
            self.cancel_btn.setText("关闭")
            self.progress_bar.hide()
            self.status_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px;")
            self.status_label.setText(f"自动更新失败：{exc}（您也可以点击左下角手动下载更新）")
            return

        def on_progress(dl_bytes, total_bytes, speed_bps, label):
            self._queue.put(("progress", dl_bytes, total_bytes, speed_bps, label))

        def run():
            try:
                use_patch = bool(plan.get("patch_mode"))
                ver = info.get("version") or "latest"
                tmp_zip = Path(_tempfile.gettempdir()) / "tde_update" / (
                    f"TDE_Patch_{ver}.zip" if use_patch else f"TDE_{ver}.zip"
                )
                try:
                    downloaded = download_release_zip(
                        plan["info"],
                        tmp_zip,
                        progress_cb=on_progress,
                        cancel_event=self._cancel_event,
                        min_bytes=int(plan["min_bytes"]),
                        patch_mode=use_patch,
                    )
                except UpdateCancelledError:
                    raise
                except UpdateIntegrityError:
                    # Digest/security/zip validation failure must abort completely (no fallback).
                    raise
                except UpdateNetworkError:
                    if not use_patch:
                        raise
                    # Only transient network failures may fall back to the full portable zip.
                    use_patch = False
                    self._queue.put(("progress", 0, int(info.get("size") or 0), 0.0, "增量包网络拉取失败，自动回退完整便携包..."))
                    tmp_zip = Path(_tempfile.gettempdir()) / "tde_update" / f"TDE_{ver}.zip"
                    downloaded = download_release_zip(
                        info,
                        tmp_zip,
                        progress_cb=on_progress,
                        cancel_event=self._cancel_event,
                        patch_mode=False,
                    )
                verified_sha = str(downloaded.get("sha256") or "").strip().lower()
                staged = stage_and_build_updater_script(
                    tmp_zip, install_dir, patch_mode=use_patch, expected_sha256=verified_sha,
                )
                self._queue.put(("progress", 1, 1, 0.0, "校验通过，正在准备重启更新..."))
                self._queue.put(("ready", staged["script_path"]))
            except UpdateCancelledError:
                self._queue.put(("cancelled",))
            except Exception as exc:
                self._queue.put(("error", str(exc)))

        self._worker_thread = _threading.Thread(target=run, name="updater.download", daemon=True)
        self._worker_thread.start()

    def _drain_events(self):
        while True:
            try:
                ev = self._queue.get_nowait()
            except Exception:
                break
            kind = ev[0]
            if kind == "checked":
                self._busy = False
                self.recheck_btn.setEnabled(True)
                self._render_release_info(ev[1])
            elif kind == "check_error":
                self._busy = False
                self.recheck_btn.setEnabled(True)
                self._render_release_info(None)
                self.status_label.setText(f"检查失败：{ev[1]}")
            elif kind == "progress":
                _, dl_b, tot_b, spd, lbl = ev
                if tot_b and tot_b > 0:
                    pct = max(0, min(100, int(dl_b * 100 / tot_b)))
                    self.progress_bar.setRange(0, 100)
                    self.progress_bar.setValue(pct)
                    mb_done = dl_b / (1024 * 1024)
                    mb_tot = tot_b / (1024 * 1024)
                    spd_txt = f" · {spd / (1024 * 1024):.1f} MB/s" if spd > 1024 else ""
                    self.status_label.setText(f"{lbl}  {mb_done:.1f} / {mb_tot:.1f} MB{spd_txt}")
                else:
                    self.progress_bar.setRange(0, 0)
                    self.status_label.setText(lbl)
            elif kind == "cancelled":
                self._busy = False
                self.recheck_btn.setEnabled(True)
                self.cancel_btn.setText("稍后")
                self.progress_bar.hide()
                self.status_label.setStyleSheet(f"color: {MUTED_HEX}; font-size: 11.5px;")
                self.status_label.setText("已取消本次下载。")
                if self._release_info:
                    self._render_release_info(self._release_info)
            elif kind == "error":
                self._busy = False
                self.recheck_btn.setEnabled(True)
                self.cancel_btn.setText("关闭")
                self.progress_bar.hide()
                self.install_btn.setEnabled(True)
                self.status_label.setStyleSheet(f"color: {WARN_HEX}; font-size: 11.5px;")
                self.status_label.setText(f"自动更新失败：{ev[1]}（您也可以点击左下角手动下载更新）")
            elif kind == "ready":
                self._busy = False
                self._poll_timer.stop()
                script_path = ev[1]
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(100)
                self.status_label.setStyleSheet(f"color: {SUCCESS_HEX}; font-size: 11.5px; font-weight: 700;")
                self.status_label.setText("更新包校验完成，正在关闭旧版并自动重启...")
                if self._on_apply_and_quit:
                    self._on_apply_and_quit(script_path)
                self.accept()

    def _open_fallback_page(self):
        url = ""
        if self._release_info:
            url = str(self._release_info.get("pan_url") or self._release_info.get("url") or "").strip()
        QDesktopServices.openUrl(QUrl(url or RELEASES_URL))

    def _handle_cancel(self):
        if self._busy:
            self._cancel_event.set()
            self.status_label.setText("正在取消下载...")
        else:
            self.reject()

    def closeEvent(self, event):
        if self._busy:
            self._cancel_event.set()
        self._poll_timer.stop()
        super().closeEvent(event)
