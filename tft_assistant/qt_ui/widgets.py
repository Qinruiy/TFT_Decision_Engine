"""Custom antialiased QPainter widgets for Scheme B (曜石毛玻璃)."""
import hashlib
import math

from PIL import Image, ImageEnhance, ImageOps
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QPolygonF,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QToolTip, QWidget,
)
from .localized import QCheckBox, QLabel, QPushButton
from ..tw_text import ui_text

from ..unit_identity import reference_directory
from ..visual_attributes import item_directory
from .theme import (
    COST_COLORS, FG_HEX, FG_SOFT_HEX, GOLD_BRIGHT_HEX, GOLD_HEX,
    MUTED_HEX, SUCCESS_HEX, qfont,
)


def _pil_to_qpixmap(pil_image):
    rgba = pil_image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimg = QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    return QPixmap.fromImage(qimg.copy())


class QtIconCache:
    """Caches rounded-clipped champion portraits and item icons per catalog snapshot."""

    def __init__(self):
        self.snapshot = None
        self.portrait_dir = None
        self.item_dir = None
        self._pixmaps = {}

    def sync(self, catalog):
        if catalog is None:
            return
        snap = getattr(catalog, "snapshot", None) or id(catalog)
        if snap != self.snapshot:
            self.snapshot = snap
            self._pixmaps.clear()
            try:
                self.portrait_dir = reference_directory(catalog)
                self.item_dir = item_directory(catalog)
            except Exception:
                self.portrait_dir = self.item_dir = None

    def get(self, identifier, size, *, item=False, dim=False, radius=8):
        if not identifier:
            return None
        folder = self.item_dir if item else self.portrait_dir
        if not folder:
            return None
        key = (item, identifier, size, dim, radius)
        if key not in self._pixmaps:
            path = folder / (hashlib.sha256(identifier.encode()).hexdigest()[:20] + ".png")
            try:
                with Image.open(path) as source:
                    icon = ImageOps.fit(source.convert("RGB"), (size, size), method=Image.Resampling.LANCZOS)
                if dim:
                    icon = ImageEnhance.Color(icon).enhance(0.32)
                    icon = ImageEnhance.Brightness(icon).enhance(0.46)
                raw = _pil_to_qpixmap(icon)
                if radius > 0:
                    rounded = QPixmap(size, size)
                    rounded.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(rounded)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                    clip = QPainterPath()
                    clip.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
                    painter.setClipPath(clip)
                    painter.drawPixmap(0, 0, raw)
                    painter.end()
                    self._pixmaps[key] = rounded
                else:
                    self._pixmaps[key] = raw
            except (OSError, ValueError):
                self._pixmaps[key] = None
        return self._pixmaps[key]


class GlassSurface(QFrame):
    """Scheme B frosted obsidian glass container with 14px corners and liquid-gold border."""

    def __init__(self, parent=None, radius=14, alpha=246, border_alpha=140, top_highlight=True):
        super().__init__(parent)
        self._radius = radius
        self._alpha = alpha
        self._border_alpha = border_alpha
        self._top_highlight = top_highlight
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)

        grad = QLinearGradient(0, 0, 0, self.height())
        grad.setColorAt(0.0, QColor(24, 27, 36, min(255, self._alpha + 10)))
        grad.setColorAt(1.0, QColor(14, 16, 22, self._alpha))
        painter.fillPath(path, QBrush(grad))

        if self._top_highlight:
            hl = QLinearGradient(rect.left() + 18, 0, rect.right() - 18, 0)
            hl.setColorAt(0.0, QColor(245, 220, 155, 0))
            hl.setColorAt(0.5, QColor(245, 220, 155, 72))
            hl.setColorAt(1.0, QColor(245, 220, 155, 0))
            painter.setPen(QPen(QBrush(hl), 1.0))
            painter.drawLine(QPointF(rect.left() + self._radius, rect.top() + 0.8),
                             QPointF(rect.right() - self._radius, rect.top() + 0.8))

        painter.setPen(QPen(QColor(229, 197, 122, self._border_alpha), 1.15))
        painter.drawPath(path)
        painter.end()


class GlassCard(QFrame):
    """Interactive frosted glass card with hover & selected gold glow."""

    clicked = Signal()
    hovered = Signal(bool)

    def __init__(self, parent=None, radius=11, active=False, highlight=False, clickable=True, tone=None):
        super().__init__(parent)
        self._radius = radius
        self._active = active
        self._highlight = highlight
        self._tone = tone  # None | "gold" | "red"
        self._hover = False
        if clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_active(self, active):
        if self._active != active:
            self._active = active
            self.update()

    def enterEvent(self, event):
        self._hover = True
        self.hovered.emit(True)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.hovered.emit(False)
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)

        if self._tone == "red":
            grad = QLinearGradient(0, 0, self.width(), self.height())
            grad.setColorAt(0.0, QColor(86, 22, 26, 248 if self._hover else 242))
            grad.setColorAt(1.0, QColor(34, 16, 20, 246))
            painter.fillPath(path, QBrush(grad))
            border = QColor(255, 96, 96, 245 if self._hover else 220)
            pen_w = 1.65
        elif self._tone == "gold":
            grad = QLinearGradient(0, 0, self.width(), self.height())
            grad.setColorAt(0.0, QColor(74, 58, 26, 248 if self._hover else 242))
            grad.setColorAt(1.0, QColor(28, 25, 19, 246))
            painter.fillPath(path, QBrush(grad))
            border = QColor(245, 220, 155, 240 if self._hover else 210)
            pen_w = 1.55
        elif self._active or self._highlight:
            grad = QLinearGradient(0, 0, self.width(), self.height())
            grad.setColorAt(0.0, QColor(54, 46, 30, 246 if self._hover else 238))
            grad.setColorAt(1.0, QColor(24, 27, 38, 244))
            painter.fillPath(path, QBrush(grad))
            border = QColor(245, 220, 155, 215 if self._hover else 160)
            pen_w = 1.25
        else:
            bg = QColor(34, 39, 53, 244) if self._hover else QColor(24, 28, 39, 234)
            painter.fillPath(path, bg)
            border = QColor(229, 197, 122, 145) if self._hover else QColor(255, 255, 255, 36)
            pen_w = 1.25 if self._hover else 1.0

        painter.setPen(QPen(border, pen_w))
        painter.drawPath(path)
        painter.end()


class PillToggle(QCheckBox):
    """Sleek frosted-glass pill toggle switch with champagne-gold active state."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(qfont(9, False))
        self.setMinimumHeight(24)

    def sizeHint(self):
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self.text()) + (8 if self.text() else 0)
        return QSize(38 + text_w, 24)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(1, (self.height() - 18) / 2, 32, 18)
        checked = self.isChecked()

        painter.setPen(QPen(QColor(229, 197, 122, 160 if checked else 55), 1.0))
        painter.setBrush(QColor(229, 197, 122, 195) if checked else QColor(255, 255, 255, 22))
        painter.drawRoundedRect(track, 9, 9)

        knob_x = track.right() - 15 if checked else track.left() + 3
        knob = QRectF(knob_x, track.top() + 3, 12, 12)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#101218") if checked else QColor("#D2D7E3"))
        painter.drawEllipse(knob)

        if self.text():
            painter.setPen(QColor(GOLD_BRIGHT_HEX if checked else FG_SOFT_HEX))
            painter.setFont(self.font())
            text_rect = QRectF(40, 0, self.width() - 40, self.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())
        painter.end()


class SegmentedSwitch(QFrame):
    """Frosted pill segmented control (e.g. MetaTFT / Academy, Win / Top4 / Avg)."""

    changed = Signal(str)

    def __init__(self, choices, initial=None, parent=None):
        super().__init__(parent)
        self.setStyleSheet(
            "SegmentedSwitch { background-color: rgba(255, 255, 255, 0.045); "
            "border: 1px solid rgba(229, 197, 122, 0.22); border-radius: 14px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        self._buttons = {}
        self._value = initial or next(iter(choices))
        for key, label in choices.items():
            btn = QPushButton(label, self)
            btn.setProperty("variant", "seg")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=key: self.set_value(k, emit=True))
            layout.addWidget(btn)
            self._buttons[key] = btn
        self._refresh()

    def value(self):
        return self._value

    def set_value(self, key, emit=False):
        if key not in self._buttons:
            return
        changed = key != self._value
        self._value = key
        self._refresh()
        if emit and changed:
            self.changed.emit(key)

    def set_enabled_keys(self, enabled_keys):
        enabled = set(enabled_keys)
        for key, btn in self._buttons.items():
            btn.setEnabled(key in enabled)

    def set_all_enabled(self, enabled):
        for btn in self._buttons.values():
            btn.setEnabled(enabled)

    def _refresh(self):
        for key, btn in self._buttons.items():
            btn.setProperty("active", "true" if key == self._value else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)


class ChampionPortrait(QWidget):
    """Rounded champion portrait with cost border, ★★★ gradient bar, and focus-mode shop/owned badges."""

    def __init__(self, unit, icon_cache, *, size=40, is_star=False, stars=0, owned=False,
                 in_shop=False, dim=False, show_name=False, on_click=None, parent=None):
        super().__init__(parent)
        self.unit = unit
        self.size_px = size
        self.is_star = is_star
        self.stars = int(stars or 0)
        self.owned = owned
        self.in_shop = in_shop
        self.dim = dim
        self.show_name = show_name
        self._on_click = on_click
        self.pixmap = icon_cache.get(unit.get("id"), size - 4, item=False, dim=dim, radius=max(4, size // 5)) if icon_cache else None
        w = size + (8 if show_name else 0)
        h = size + (16 if show_name else 0)
        self.setFixedSize(w, h)
        base_tip = ui_text(unit.get("name", ""))
        if on_click:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            target_lbl = "三星" if is_star else "二星"
            done_now = (self.stars >= 3) if is_star else (self.stars >= 2)
            state_lbl = f"已标记{target_lbl}（商店停亮）· 单击恢复高亮" if done_now else f"单击快速标记已{target_lbl}（立即停止商店高亮）"
            self.setToolTip(ui_text(f"{base_tip}\n{state_lbl}"))
        else:
            self.setToolTip(base_tip)

    def mousePressEvent(self, event):
        if self._on_click and event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        s = self.size_px
        x0 = (self.width() - s) / 2
        outer = QRectF(x0 + 1, 1, s - 2, s - 2)
        radius = max(5, s // 4.5)

        if self.in_shop:
            border_color = QColor(SUCCESS_HEX)
            bw = 2.4
        elif self.owned or self.is_star:
            border_color = QColor(GOLD_BRIGHT_HEX)
            bw = 2.0
        else:
            border_color = QColor(COST_COLORS.get(self.unit.get("cost"), "#6B7280"))
            if self.dim:
                border_color.setAlpha(110)
            bw = 1.6

        bg_path = QPainterPath()
        bg_path.addRoundedRect(outer, radius, radius)
        painter.fillPath(bg_path, QColor("#181B24"))

        if self.pixmap:
            painter.drawPixmap(int(x0 + 2), 2, self.pixmap)
        else:
            painter.setPen(QColor(MUTED_HEX if self.dim else FG_HEX))
            painter.setFont(qfont(8, True))
            painter.drawText(outer, Qt.AlignmentFlag.AlignCenter, ui_text(self.unit.get("name") or "?")[:2])

        show_star_bar = self.is_star or self.stars >= 2
        if show_star_bar:
            fade = QLinearGradient(0, s - 16, 0, s - 1)
            fade.setColorAt(0.0, QColor(8, 10, 14, 0))
            fade.setColorAt(1.0, QColor(8, 10, 14, 235))
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(x0 + 2, 2, s - 4, s - 4), max(4, radius - 1), max(4, radius - 1))
            painter.save()
            painter.setClipPath(clip)
            painter.fillRect(QRectF(x0 + 2, s - 15, s - 4, 14), QBrush(fade))
            if self.stars >= 3:
                star_txt, star_col = "★★★", "#F3D58D"
            elif self.stars >= 2 and not self.is_star:
                star_txt, star_col = "★★", "#DCE8F8"
            elif self.is_star:
                star_txt, star_col = "★★★", GOLD_BRIGHT_HEX
            else:
                star_txt, star_col = "★★", "#DCE8F8"
            painter.setPen(QColor(star_col))
            painter.setFont(qfont(6, True))
            painter.drawText(QRectF(x0 + 2, s - 13, s - 4, 11), Qt.AlignmentFlag.AlignCenter, star_txt)
            painter.restore()

        painter.setPen(QPen(border_color, bw))
        painter.drawPath(bg_path)

        # Shop / Owned corner badge
        if self.in_shop or self.owned:
            badge_rect = QRectF(x0 + s - 15, 0.5, 14.5, 13.5)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(SUCCESS_HEX if self.in_shop else GOLD_HEX))
            painter.drawRoundedRect(badge_rect, 4, 4)
            painter.setPen(QColor("#0B0D12"))
            painter.setFont(qfont(7, True))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, "店" if self.in_shop else "✓")

        if self.show_name:
            name_color = SUCCESS_HEX if self.in_shop else (GOLD_BRIGHT_HEX if self.is_star else (MUTED_HEX if self.dim else FG_SOFT_HEX))
            painter.setPen(QColor(name_color))
            painter.setFont(qfont(7, self.in_shop))
            painter.drawText(QRectF(0, s + 1, self.width(), 14), Qt.AlignmentFlag.AlignCenter, ui_text(self.unit.get("name") or "")[:4])
        painter.end()


class HexBoardWidget(QWidget):
    """Smooth antialiased 4x7 hexagonal TFT positioning board: icon-only tiles + ★★★ gold priority badges."""

    def __init__(self, cells, icon_cache, *, height=156, parent=None):
        super().__init__(parent)
        self.cells = {cell["board_index"]: cell for cell in (cells or []) if 0 <= cell.get("board_index", -1) < 28}
        self.icon_cache = icon_cache
        self._hex_centers = []
        self.setMouseTracking(True)
        self.setMinimumHeight(height)
        self.setMaximumHeight(height + 10)

    def mouseMoveEvent(self, event):
        pos = event.position()
        for cx, cy, r, unit in self._hex_centers:
            if (pos.x() - cx) ** 2 + (pos.y() - cy) ** 2 <= (r * 0.92) ** 2:
                if unit.get("is_special"):
                    label = unit.get("tooltip") or unit.get("name", "")
                else:
                    label = unit.get("name", "") + (" ★★★（优先追三）" if (unit.get("is_three_star") or unit.get("stars") == 3) else "")
                QToolTip.showText(event.globalPosition().toPoint(), ui_text(label), self)
                return
        QToolTip.hideText()
        super().mouseMoveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        w, h = self.width(), self.height()
        bg = QRectF(0.5, 0.5, w - 1, h - 1)
        bg_path = QPainterPath()
        bg_path.addRoundedRect(bg, 10, 10)
        painter.fillPath(bg_path, QColor(255, 255, 255, 10))
        painter.setPen(QPen(QColor(229, 197, 122, 55), 1.0))
        painter.drawPath(bg_path)

        step = max(24.0, min(54.0, (w - 16) / 7.6, (h - 14) / 3.9))
        radius = step / math.sqrt(3)
        left = (w - step * 7.5) / 2
        cy = h / 2.0
        icon_size = max(22, int(radius * 1.92))
        self._hex_centers = []

        for idx in range(28):
            row, col = divmod(idx, 7)
            cx = left + step * (col + 0.5 + (row % 2) * 0.5)
            y = cy + 1.48 * radius * (row - 1.5)
            poly = QPolygonF([
                QPointF(cx + radius * math.sin(i * math.pi / 3), y + radius * math.cos(i * math.pi / 3))
                for i in range(6)
            ])
            unit = self.cells.get(idx)
            if not unit:
                painter.setBrush(QColor(14, 17, 24, 150))
                painter.setPen(QPen(QColor(229, 197, 122, 46), 1.0))
                painter.drawPolygon(poly)
                continue
            self._hex_centers.append((cx, y, radius, unit))

            is_special = bool(unit.get("is_special"))
            is_star = (not is_special) and bool(unit.get("is_three_star") or unit.get("stars") == 3)
            if is_special:
                accent_hex = unit.get("special_accent") or GOLD_BRIGHT_HEX
                bg_hex = unit.get("special_bg") or "#2B1622"
                border_color = QColor(accent_hex)
                inner_r = radius - 1.2
                inner_poly = QPolygonF([
                    QPointF(cx + inner_r * math.sin(i * math.pi / 3), y + inner_r * math.cos(i * math.pi / 3))
                    for i in range(6)
                ])
                clip_path = QPainterPath()
                clip_path.addPolygon(inner_poly)
                clip_path.closeSubpath()

                painter.save()
                painter.setClipPath(clip_path)
                grad = QLinearGradient(cx, y - inner_r, cx, y + inner_r)
                grad.setColorAt(0.0, QColor(accent_hex).darker(180))
                grad.setColorAt(1.0, QColor(bg_hex))
                painter.fillPath(clip_path, QBrush(grad))

                # Small crisp diamond marker near top of hex
                dm_y = y - radius * 0.42
                dm_r = max(2.4, radius * 0.14)
                diamond = QPolygonF([
                    QPointF(cx, dm_y - dm_r),
                    QPointF(cx + dm_r, dm_y),
                    QPointF(cx, dm_y + dm_r),
                    QPointF(cx - dm_r, dm_y),
                ])
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(GOLD_BRIGHT_HEX))
                painter.drawPolygon(diamond)

                short_lbl = ui_text(unit.get("name") or unit.get("short_label") or "")[:2]
                lbl_rect = QRectF(cx - radius * 0.85, y - radius * 0.18, radius * 1.70, radius * 0.92)
                painter.setPen(QColor("#FFF8EE"))
                painter.setFont(qfont(8 if step < 44 else 9, True))
                painter.drawText(lbl_rect, Qt.AlignmentFlag.AlignCenter, short_lbl)
                painter.restore()

                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(border_color, 2.2))
                painter.drawPolygon(poly)
                continue

            cost_color = QColor(COST_COLORS.get(unit.get("cost"), GOLD_HEX))
            border_color = QColor(GOLD_BRIGHT_HEX) if is_star else cost_color

            # Fill base hex & clip champion portrait cleanly to the inner hexagon (no Chinese text).
            inner_r = radius - 1.2
            inner_poly = QPolygonF([
                QPointF(cx + inner_r * math.sin(i * math.pi / 3), y + inner_r * math.cos(i * math.pi / 3))
                for i in range(6)
            ])
            clip_path = QPainterPath()
            clip_path.addPolygon(inner_poly)
            clip_path.closeSubpath()

            painter.save()
            painter.setClipPath(clip_path)
            painter.fillPath(clip_path, QColor(24, 27, 36, 235))
            pix = self.icon_cache.get(unit.get("id"), icon_size, item=False, radius=0) if (self.icon_cache and unit.get("id")) else None
            if pix:
                painter.drawPixmap(int(cx - icon_size / 2), int(y - icon_size / 2), pix)
            if is_star:
                fade_h = max(13.0, radius * 0.62)
                fade = QLinearGradient(0, y + radius - fade_h - 3, 0, y + radius)
                fade.setColorAt(0.0, QColor(8, 10, 14, 0))
                fade.setColorAt(0.45, QColor(8, 10, 14, 210))
                fade.setColorAt(1.0, QColor(8, 10, 14, 245))
                painter.fillRect(QRectF(cx - radius, y + radius - fade_h - 3, radius * 2, fade_h + 4), QBrush(fade))
            painter.restore()

            # Hex border (bright champagne gold glow for priority 3-star cores, cost-colored for others)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(border_color, 2.3 if is_star else 1.6))
            painter.drawPolygon(poly)

            # Crisp ★★★ priority rolling badge at bottom of hex
            if is_star:
                pill_w = max(26.0, min(step * 0.86, 36.0))
                pill_h = 11.5
                pill_rect = QRectF(cx - pill_w / 2, y + radius * 0.34, pill_w, pill_h)
                painter.setPen(QPen(QColor(245, 220, 155, 180), 0.8))
                painter.setBrush(QColor(12, 14, 20, 230))
                painter.drawRoundedRect(pill_rect, 4.5, 4.5)
                painter.setPen(QColor(GOLD_BRIGHT_HEX))
                painter.setFont(qfont(6 if step < 44 else 7, True))
                painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, "★★★")
        painter.end()


class ComponentTile(QWidget):
    """Clickable component icon with left-click (+1) / right-click (-1) and gold count pill."""

    changed = Signal(str, int)
    hovered_name = Signal(str)

    def __init__(self, identifier, name, icon_cache, parent=None):
        super().__init__(parent)
        self.identifier = identifier
        self.comp_name = name
        self.count = 0
        self._hover = False
        self.pixmap = icon_cache.get(identifier, 28, item=True, radius=6) if icon_cache else None
        self.setFixedSize(34, 34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(ui_text(f"{name}（左键 +1 / 右键 -1）"))

    def set_count(self, count):
        if self.count != count:
            self.count = count
            self.update()

    def enterEvent(self, event):
        self._hover = True
        self.hovered_name.emit(self.comp_name)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.hovered_name.emit("")
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.changed.emit(self.identifier, 1)
        elif event.button() == Qt.MouseButton.RightButton:
            self.changed.emit(self.identifier, -1)
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 1, 32, 32)
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        painter.fillPath(path, QColor(255, 255, 255, 20 if self._hover else 10))
        if self.pixmap:
            painter.drawPixmap(3, 3, self.pixmap)
        else:
            painter.setPen(QColor(FG_HEX))
            painter.setFont(qfont(7, True))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, ui_text(self.comp_name)[:2])
        border = QColor(GOLD_BRIGHT_HEX) if (self.count > 0 or self._hover) else QColor(229, 197, 122, 58)
        painter.setPen(QPen(border, 1.6 if self.count > 0 else 1.0))
        painter.drawPath(path)
        if self.count > 0:
            badge = QRectF(16, 17, 16, 15)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(GOLD_HEX))
            painter.drawRoundedRect(badge, 5, 5)
            painter.setPen(QColor("#0B0D12"))
            painter.setFont(qfont(8, True))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, str(self.count))
        painter.end()


def pill_badge(text, color=GOLD_BRIGHT_HEX, bg="rgba(229, 197, 122, 0.16)", border="rgba(229, 197, 122, 0.36)"):
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f"background-color: {bg}; color: {color}; border: 1px solid {border}; "
        "border-radius: 10px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
    )
    return lbl
