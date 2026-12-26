"""Custom liquid-glass widgets, validated numeric inputs, and dialogs for OBS Monitor."""
from __future__ import annotations

import re
import sys

from PySide6.QtCore import (
    QEasingCurve, QEvent, QLocale, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath,
    QPen, QRadialGradient, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea,
    QSpinBox, QStyledItemDelegate, QToolButton, QVBoxLayout, QWidget,
)

from desktop_theme import (
    PALETTES, _paint_card_shadow, _rgba, render_ambient_backdrops,
)
from platform_support import animations_enabled
from settings import _INVISIBLE_EDGE_CHARS


def _animations_enabled():
    # Resolve via desktop_ui when loaded so tests patching desktop_ui.animations_enabled keep working.
    ui_mod = sys.modules.get("desktop_ui")
    checker = getattr(ui_mod, "animations_enabled", None) if ui_mod is not None else None
    return checker() if callable(checker) else animations_enabled()


def _find_theme_owner(widget):
    owner = widget.window()
    if owner is not None and not hasattr(owner, "palette_values"):
        parent = owner.parentWidget()
        while parent is not None:
            if hasattr(parent, "palette_values"):
                return parent
            parent = parent.parentWidget()
    return owner


def _find_backdrop(widget):
    node = widget.parentWidget()
    while node is not None:
        if isinstance(node, GlassBackdrop):
            return node
        node = node.parentWidget()
    return None


def text(value, role="body"):
    result = QLabel(value)
    result.setProperty("role", role)
    if role == "clock":
        result.setMinimumHeight(46)
    elif role in ("metric", "metricSmall"):
        result.setMinimumHeight(28)
    return result


class GlassBackdrop(QWidget):
    """Living ambient canvas that supplies blurred refractive backing and casts glass shadows."""

    def __init__(self, theme_owner_getter, parent=None, object_name="workspace"):
        super().__init__(parent)
        self.setObjectName(object_name)
        self._theme_owner_getter = theme_owner_getter
        self._phase = 0.0
        self._state_mode = None
        self._pointer_pos = None
        self._raw_pixmap = None
        self._blur_pixmap = None
        self._cache_key = None
        self._glass_cards = []
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def register_card(self, card_widget):
        if card_widget not in self._glass_cards:
            self._glass_cards.append(card_widget)

    def unregister_card(self, card_widget):
        if card_widget in self._glass_cards:
            self._glass_cards.remove(card_widget)

    def palette_values(self):
        owner = self._theme_owner_getter()
        return getattr(owner, "palette_values", PALETTES["light"])

    def set_ambient_state(self, mode=None, phase=None):
        changed = False
        if mode is not None and mode != self._state_mode:
            self._state_mode = mode
            changed = True
        if phase is not None and abs(phase - self._phase) > 0.008:
            self._phase = phase
            changed = True
        if changed:
            self._cache_key = None
            self.update()
            for widget in list(self._glass_cards):
                try:
                    if widget.isVisible():
                        widget.update()
                except RuntimeError:
                    self._glass_cards.remove(widget)

    def _point_affects_card(self, card_widget, pos):
        if pos is None:
            return False
        origin = card_widget.mapTo(self, QPoint(0, 0))
        w, h = float(card_widget.width()), float(card_widget.height())
        radius = max(w, h) * 0.58 + 4.0
        rect = QRectF(origin.x(), origin.y(), w, h).adjusted(-radius, -radius, radius, radius)
        return rect.contains(QPointF(pos))

    def set_pointer_pos(self, pos):
        if pos == self._pointer_pos:
            return
        old_pos = self._pointer_pos
        self._pointer_pos = pos
        for widget in list(self._glass_cards):
            try:
                if not widget.isVisible() or widget.width() <= 0 or widget.height() <= 0:
                    continue
                if self._point_affects_card(widget, old_pos) or self._point_affects_card(widget, pos):
                    widget.update()
            except RuntimeError:
                self._glass_cards.remove(widget)

    def pointer_pos(self):
        return self._pointer_pos

    def release_backdrops(self):
        self._raw_pixmap = None
        self._blur_pixmap = None
        self._cache_key = None

    def invalidate(self):
        self._cache_key = None
        self.update()
        for widget in list(self._glass_cards):
            try:
                if widget.isVisible():
                    widget.update()
            except RuntimeError:
                self._glass_cards.remove(widget)

    def _ensure_backdrops(self):
        w = max(1, self.width())
        h = max(1, self.height())
        p = self.palette_values()
        key = (w, h, p["bg"], p["bg_deep"], self._state_mode, round(self._phase, 2))
        if key == self._cache_key and self._raw_pixmap is not None and self._blur_pixmap is not None:
            return self._raw_pixmap, self._blur_pixmap
        raw, blurred = render_ambient_backdrops(w, h, p, self._phase, self._state_mode)
        self._raw_pixmap = raw
        self._blur_pixmap = blurred
        self._cache_key = key
        return raw, blurred

    def blurred_pixmap(self):
        _, blurred = self._ensure_backdrops()
        return blurred

    def paintEvent(self, event):
        raw, _ = self._ensure_backdrops()
        p = self.palette_values()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(0, 0, raw)
        # Cast crisp ambient shadows beneath every visible direct/nested glass card.
        for widget in list(self._glass_cards):
            try:
                if not widget.isVisible() or widget.width() <= 0 or widget.height() <= 0:
                    continue
                origin = widget.mapTo(self, QPoint(0, 0))
                rect = QRectF(origin.x(), origin.y(), widget.width(), widget.height())
                clip_rect = None
                node = widget.parentWidget()
                while node is not None and node is not self:
                    if isinstance(node, QScrollArea):
                        vp = node.viewport()
                        vp_origin = vp.mapTo(self, QPoint(0, 0))
                        clip_rect = QRectF(vp_origin.x(), vp_origin.y(), vp.width(), vp.height())
                        break
                    node = node.parentWidget()
                painter.save()
                if clip_rect is not None:
                    painter.setClipRect(clip_rect)
                _paint_card_shadow(painter, rect, widget.radius, p)
                painter.restore()
            except RuntimeError:
                self._glass_cards.remove(widget)
        painter.end()


class GlassCard(QFrame):
    """True refractive glass panel with blurred backdrop crop, Fresnel rim & pointer sheen."""

    def __init__(self, radius=18, elevation="default", parent=None):
        super().__init__(parent)
        self.setProperty("kind", "glassCard")
        self.radius = radius
        self.elevation = elevation
        self._backdrop = None
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def showEvent(self, event):
        super().showEvent(event)
        backdrop = _find_backdrop(self)
        if backdrop is not self._backdrop:
            if self._backdrop is not None:
                self._backdrop.unregister_card(self)
            self._backdrop = backdrop
            if backdrop is not None:
                backdrop.register_card(self)

    def hideEvent(self, event):
        if self._backdrop is not None:
            self._backdrop.update()
        super().hideEvent(event)

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        backdrop = self._backdrop or _find_backdrop(self)
        fill_rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        fill_path = QPainterPath()
        fill_path.addRoundedRect(fill_rect, self.radius, self.radius)
        border_rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        border_path = QPainterPath()
        border_path.addRoundedRect(border_rect, max(1.0, self.radius - 0.25), max(1.0, self.radius - 0.25))

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # Use fillPath instead of setClipPath to guarantee sub-pixel anti-aliased rounded edges.
        # 1. Sample blurred backdrop with subtle optical lens magnification (refraction ~1.045x).
        if backdrop is not None and backdrop.width() > 0 and backdrop.height() > 0:
            blurred = backdrop.blurred_pixmap()
            bw, bh = float(blurred.width()), float(blurred.height())
            lw, lh = float(backdrop.width()), float(backdrop.height())
            rx, ry = bw / lw, bh / lh
            origin = self.mapTo(backdrop, QPoint(0, 0))
            scale_factor = 1.045
            cx = origin.x() + self.width() * 0.5
            cy = origin.y() + self.height() * 0.5
            src_w = min(lw, self.width() / scale_factor)
            src_h = min(lh, self.height() / scale_factor)
            if src_w > 0.0 and src_h > 0.0:
                src_x = max(0.0, min(lw - src_w, cx - src_w * 0.5))
                src_y = max(0.0, min(lh - src_h, cy - src_h * 0.5))
                brush = QBrush(blurred)
                transform = QTransform()
                sx = self.width() / (src_w * rx)
                sy = self.height() / (src_h * ry)
                transform.translate(-src_x * rx * sx, -src_y * ry * sy)
                transform.scale(sx, sy)
                brush.setTransform(transform)
                painter.fillPath(fill_path, brush)

        # 2. Translucent tinted glass body.
        fill_key = "glass_fill_low" if self.elevation == "low" else "glass_fill"
        painter.fillPath(fill_path, _rgba(p[fill_key]))

        # 3. Diagonal skylight reflection sheen.
        sheen = QLinearGradient(0, 0, self.width() * 0.85, self.height())
        sheen.setColorAt(0.0, _rgba(p["glass_sheen_top"]))
        sheen.setColorAt(0.38, QColor(255, 250, 245, 4 if p is PALETTES["dark"] else 8))
        sheen.setColorAt(0.72, QColor(255, 255, 255, 0))
        sheen.setColorAt(1.0, _rgba(p["glass_sheen_bottom"]))
        painter.fillPath(fill_path, sheen)

        # 4. Dynamic cursor-tracking specular glint.
        if backdrop is not None:
            pointer = backdrop.pointer_pos()
            if pointer is not None:
                local = self.mapFrom(backdrop, pointer)
                radius = max(self.width(), self.height()) * 0.58
                spot = QRadialGradient(QPointF(local), radius)
                sc = _rgba(p["glass_spot"])
                spot.setColorAt(0.0, sc)
                spot.setColorAt(0.5, QColor(sc.red(), sc.green(), sc.blue(), int(sc.alpha() * 0.25)))
                spot.setColorAt(1.0, QColor(sc.red(), sc.green(), sc.blue(), 0))
                painter.fillPath(fill_path, spot)

        # 5. Clean single anti-aliased Fresnel rim highlight border inset from outer edge.
        rim = QLinearGradient(0, 0, self.width() * 0.72, self.height())
        rim.setColorAt(0.0, _rgba(p["glass_rim_top"]))
        rim.setColorAt(0.38, _rgba(p["glass_rim_mid"]))
        rim.setColorAt(0.70, QColor(255, 248, 240, 6 if p is PALETTES["dark"] else 10))
        rim.setColorAt(1.0, _rgba(p["glass_rim_bottom"]))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim, 1.0))
        painter.drawPath(border_path)
        painter.end()


class GlassInset(QFrame):
    """Recessed optical glass well used for nested metric readouts."""

    def __init__(self, radius=13, parent=None):
        super().__init__(parent)
        self.setProperty("kind", "glassInset")
        self.radius = radius

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        fill_rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        fill_path = QPainterPath()
        fill_path.addRoundedRect(fill_rect, self.radius, self.radius)
        border_rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        border_path = QPainterPath()
        border_path.addRoundedRect(border_rect, max(1.0, self.radius - 0.25), max(1.0, self.radius - 0.25))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillPath(fill_path, _rgba(p["inset_fill"]))

        depth = QLinearGradient(0, fill_rect.top(), 0, fill_rect.top() + min(22.0, fill_rect.height()))
        sh = _rgba(p["inset_shadow"])
        depth.setColorAt(0.0, sh)
        depth.setColorAt(1.0, QColor(sh.red(), sh.green(), sh.blue(), 0))
        painter.fillPath(fill_path, depth)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(_rgba(p["inset_border"]), 1.0))
        painter.drawPath(border_path)
        painter.end()


class BrandMark(QWidget):
    """Crisp anti-aliased brand glyph replacing QLabel stylesheet corners."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("brandMark")
        self.setFixedSize(34, 34)

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        path = QPainterPath()
        path.addRoundedRect(rect, 9.5, 9.5)
        grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        grad.setColorAt(0.0, QColor("#e55e36"))
        grad.setColorAt(1.0, QColor("#c84420"))
        painter.fillPath(path, grad)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        outline = QColor(255, 166, 134, 68) if dark else QColor(156, 46, 18, 76)
        painter.setPen(QPen(outline, 1.0))
        painter.drawPath(path)
        cx, cy = rect.center().x(), rect.center().y()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QPointF(cx, cy), 5.5, 5.5)
        painter.end()


class QRCodeWidget(QLabel):
    """Anti-aliased QR container that swaps seamlessly to a recessed glass well when empty."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setObjectName("pairingCode")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedSize(116, 116)
        self.setWordWrap(True)

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        pm = self.pixmap()
        has_qr = pm is not None and not pm.isNull()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        path = QPainterPath()
        path.addRoundedRect(rect, 14.0, 14.0)
        if has_qr:
            bg = QColor(p["qr_bg"])
            border = QColor(255, 240, 224, 34) if dark else QColor(112, 96, 80, 34)
        else:
            bg = QColor("#161413") if dark else QColor("#f5efe7")
            border = QColor(245, 230, 214, 22) if dark else QColor(112, 96, 80, 30)
        painter.fillPath(path, bg)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border, 1.0))
        painter.drawPath(path)
        if has_qr:
            size = pm.deviceIndependentSize()
            x = (self.width() - size.width()) * 0.5
            y = (self.height() - size.height()) * 0.5
            painter.drawPixmap(QPointF(x, y), pm)
        else:
            painter.setFont(self.font())
            painter.setPen(QColor(p["muted"]))
            painter.drawText(
                self.rect().adjusted(8, 8, -8, -8),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self.text(),
            )
        painter.end()


class GlassProgressBar(QProgressBar):
    """Liquid-glass capsule progress bar keeping stylesheet color contract intact."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._chunk_color = QColor("#266fa1")
        self._track_color = QColor(120, 104, 88, 34)
        self._highlight = QColor(255, 255, 255, 110)
        self._visual_key = None

    def set_visual_colors(self, chunk_hex, track_rgba, highlight_rgba):
        key = (str(chunk_hex), track_rgba, highlight_rgba)
        if key == self._visual_key:
            return
        self._visual_key = key
        self._chunk_color = QColor(chunk_hex)
        self._track_color = _rgba(track_rgba)
        self._highlight = _rgba(highlight_rgba)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.0, 0.5, 0.0, -0.5)
        radius = rect.height() * 0.5
        track_path = QPainterPath()
        track_path.addRoundedRect(rect, radius, radius)
        painter.fillPath(track_path, self._track_color)

        span = max(1, self.maximum() - self.minimum())
        ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / span))
        if ratio > 0.0:
            fill_w = max(rect.height(), rect.width() * ratio)
            fill_rect = QRectF(rect.left(), rect.top(), min(rect.width(), fill_w), rect.height())
            fill_path = QPainterPath()
            fill_path.addRoundedRect(fill_rect, radius, radius)
            painter.save()
            painter.setClipPath(track_path)
            grad = QLinearGradient(fill_rect.left(), fill_rect.top(), fill_rect.right(), fill_rect.bottom())
            grad.setColorAt(0.0, self._chunk_color.lighter(114))
            grad.setColorAt(1.0, self._chunk_color)
            painter.fillPath(fill_path, grad)
            painter.setClipPath(fill_path, Qt.ClipOperation.IntersectClip)
            shine = QRectF(fill_rect.left(), fill_rect.top(), fill_rect.width(), fill_rect.height() * 0.48)
            painter.fillRect(shine, self._highlight)
            painter.restore()
        painter.end()


class GlassComboBox(QComboBox):
    """Combo box with a crisp HiDPI custom chevron indicator."""

    def paintEvent(self, event):
        super().paintEvent(event)
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(p["muted"] if self.isEnabled() else p["disabled"])
        painter.setPen(QPen(color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        cx = self.width() - 14.0
        cy = self.height() * 0.5
        path = QPainterPath()
        path.moveTo(cx - 3.8, cy - 1.6)
        path.lineTo(cx, cy + 2.2)
        path.lineTo(cx + 3.8, cy - 1.6)
        painter.drawPath(path)
        painter.end()


class SegmentedThemeBar(QFrame):
    """Apple-style segmented glass switcher with a smooth sliding indicator pill."""

    SLOT_WIDTH = 64

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("themeGroup")
        self._position = 0.0  # 0.0 = light (left), 1.0 = dark (right)
        self._animation = None
        self.buttons = {}
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        for theme, title in (("light", "浅色"), ("dark", "深色")):
            button = QPushButton(title)
            button.setCheckable(True)
            button.setProperty("kind", "theme")
            button.setFixedSize(self.SLOT_WIDTH, 26)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(button)
            self._group.addButton(button)
            self.buttons[theme] = button

    def set_active_theme(self, theme, animate=True):
        target = 1.0 if theme == "dark" else 0.0
        if self._animation is not None:
            self._animation.stop()
            self._animation.deleteLater()
            self._animation = None
        if animate and self.isVisible() and _animations_enabled() and abs(self._position - target) > 0.01:
            anim = self._animation = QVariantAnimation(self)
            anim.setDuration(250)
            anim.setStartValue(self._position)
            anim.setEndValue(target)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.valueChanged.connect(self._set_position)
            anim.finished.connect(self._clear_animation)
            anim.start()
        else:
            self._position = target
            self.update()

    def _set_position(self, value):
        self._position = float(value)
        self.update()

    def _clear_animation(self):
        if self._animation is not None:
            self._animation.deleteLater()
            self._animation = None

    def stop_animation(self):
        if self._animation is not None:
            self._animation.stop()
            self._animation.deleteLater()
            self._animation = None

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        outer = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        painter.setPen(QPen(QColor(56, 50, 45, 195) if dark else QColor(120, 104, 88, 36), 1.0))
        painter.setBrush(QColor(24, 21, 19, 175) if dark else QColor(235, 228, 218, 128))
        painter.drawRoundedRect(outer, 10, 10)

        slot_w = float(self.SLOT_WIDTH)
        x = 3.0 + self._position * (slot_w + 2.0)
        pill = QRectF(x, 3.0, slot_w, max(16.0, self.height() - 6.0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 82 if dark else 22))
        painter.drawRoundedRect(pill.adjusted(0, 1.2, 0, 1.2), 7.5, 7.5)
        pill_grad = QLinearGradient(pill.left(), pill.top(), pill.left(), pill.bottom())
        if dark:
            pill_grad.setColorAt(0.0, QColor(72, 65, 59, 240))
            pill_grad.setColorAt(1.0, QColor(48, 43, 39, 232))
            rim = QColor(255, 238, 220, 38)
        else:
            pill_grad.setColorAt(0.0, QColor(255, 255, 255, 248))
            pill_grad.setColorAt(1.0, QColor(248, 243, 236, 236))
            rim = QColor(255, 255, 255, 220)
        painter.setBrush(pill_grad)
        painter.setPen(QPen(rim, 1.0))
        painter.drawRoundedRect(pill.adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
        painter.end()


def card(margins=(18, 16, 18, 16), spacing=10, radius=18, elevation="default"):
    frame = GlassCard(radius=radius, elevation=elevation)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


class ToggleSwitch(QCheckBox):
    def __init__(self):
        super().__init__()
        self.setFixedSize(42, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._knob_pos = 0.0
        self._animation = None
        self.toggled.connect(self._animate_to_state)

    def hitButton(self, position):
        return self.rect().contains(position)

    def _animate_to_state(self, checked):
        target = 1.0 if checked else 0.0
        if self._animation is not None:
            self._animation.stop()
            self._animation.deleteLater()
            self._animation = None
        if self.isVisible() and _animations_enabled():
            anim = self._animation = QVariantAnimation(self)
            anim.setDuration(210)
            anim.setStartValue(self._knob_pos)
            anim.setEndValue(target)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.valueChanged.connect(self._set_knob)
            anim.finished.connect(self._finish_animation)
            anim.start()
        else:
            self._knob_pos = target
            self.update()

    def _set_knob(self, value):
        self._knob_pos = float(value)
        self.update()

    def _finish_animation(self):
        if self._animation is not None:
            self._animation.deleteLater()
            self._animation = None

    def stop_animation(self):
        if self._animation is not None:
            self._animation.stop()
            self._animation.deleteLater()
            self._animation = None

    def setChecked(self, checked):
        changed = self.isChecked() != bool(checked)
        super().setChecked(checked)
        if self.signalsBlocked() or not changed:
            self.stop_animation()
            self._knob_pos = 1.0 if checked else 0.0
            self.update()

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        t = self._knob_pos
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        track = QRectF(1.0, 2.0, 40.0, 20.0)
        off_c = QColor(42, 38, 34, 218) if dark else QColor(112, 96, 80, 52)
        on_c = QColor(p["text_secondary"]) if not dark else QColor(138, 126, 114, 236)
        track_c = QColor(
            round(off_c.red() + (on_c.red() - off_c.red()) * t),
            round(off_c.green() + (on_c.green() - off_c.green()) * t),
            round(off_c.blue() + (on_c.blue() - off_c.blue()) * t),
            round(off_c.alpha() + (on_c.alpha() - off_c.alpha()) * t),
        )
        hovered = self.underMouse() and self.isEnabled()
        border_c = (
            QColor(116, 105, 94, 224) if hovered else QColor(78, 70, 62, 200)
        ) if dark else (
            QColor(112, 96, 80, 82) if hovered else QColor(112, 96, 80, 48)
        )
        painter.setBrush(track_c)
        painter.setPen(QPen(border_c, 1.0))
        painter.drawRoundedRect(track, 10.0, 10.0)

        knob_x = 3.5 + t * 19.0
        knob_rect = QRectF(knob_x, 4.5, 15.0, 15.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 86 if dark else 36))
        painter.drawEllipse(knob_rect.adjusted(0, 1.0, 0, 1.0))
        knob_grad = QLinearGradient(knob_rect.left(), knob_rect.top(), knob_rect.left(), knob_rect.bottom())
        if dark:
            top_c = QColor(
                round(200 + (251 - 200) * t),
                round(191 + (248 - 191) * t),
                round(181 + (244 - 181) * t),
            )
            bot_c = QColor(
                round(168 + (232 - 168) * t),
                round(159 + (224 - 159) * t),
                round(149 + (214 - 149) * t),
            )
            knob_grad.setColorAt(0.0, top_c)
            knob_grad.setColorAt(1.0, bot_c)
        else:
            knob_grad.setColorAt(0.0, QColor("#ffffff"))
            knob_grad.setColorAt(1.0, QColor("#ede7df"))
        painter.setBrush(knob_grad)
        painter.drawEllipse(knob_rect)

        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(p["accent"]), 1.25))
            painter.drawRoundedRect(QRectF(1.0, 1.0, 40.0, 22.0), 11.0, 11.0)
        painter.end()


class ChoiceCheck(QCheckBox):
    def __init__(self, title):
        super().__init__(title)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._dimmed = False

    def set_dimmed(self, dimmed):
        if self._dimmed != dimmed:
            self._dimmed = dimmed
            self.update()

    def hitButton(self, position):
        return self.rect().contains(position)

    def paintEvent(self, event):
        owner = _find_theme_owner(self)
        p = getattr(owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        hovered = self.underMouse() and self.isEnabled()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        y = round((self.height() - 17.0) * 0.5)
        box = QRectF(1.0, y, 17.0, 17.0)
        if self.isChecked():
            fill = QColor("#2c2824") if dark else QColor(255, 253, 250, 228)
            border = p["line"] if self._dimmed else (p["accent"] if hovered else p["line_strong"])
        else:
            fill = QColor("#171513") if dark else QColor(255, 252, 248, 136)
            border = p["line_strong"] if hovered else p["line"]
        painter.setPen(QPen(QColor(border), 1.0))
        painter.setBrush(fill)
        painter.drawRoundedRect(box, 5.0, 5.0)
        if self.isChecked():
            check_color = p["disabled_icon"] if self._dimmed else p["text"]
            painter.setPen(QPen(QColor(check_color), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawLine(QPointF(5.0, y + 8.6), QPointF(8.0, y + 11.7))
            painter.drawLine(QPointF(8.0, y + 11.7), QPointF(13.8, y + 5.6))
        painter.setPen(QColor(p["muted"] if self._dimmed else p["text"]))
        painter.drawText(self.rect().adjusted(25, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, self.text())
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(p["accent"]), 1.0))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75), 6.0, 6.0)
        painter.end()


class ValidatedSpinBox(QSpinBox):
    """Preserve invalid user text across focus loss and Enter so save validation never silently reverts it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLocale(QLocale.c())
        self.setGroupSeparatorShown(False)

    def _normalized_valid_text(self):
        raw = self.lineEdit().text().strip(_INVISIBLE_EDGE_CHARS)
        if raw.isascii() and raw.isdigit():
            value = int(raw)
            if self.minimum() <= value <= self.maximum():
                return str(value)
        return None

    def _parsed_valid_value(self):
        normalized = self._normalized_valid_text()
        return int(normalized) if normalized is not None else None

    def hasAcceptableInput(self):
        return self._normalized_valid_text() is not None

    def focusOutEvent(self, event):
        normalized = self._normalized_valid_text()
        if normalized is not None:
            if self.lineEdit().text() != normalized:
                self.lineEdit().setText(normalized)
            super().focusOutEvent(event)
        else:
            QWidget.focusOutEvent(self, event)
            self.lineEdit().deselect()
            self.update()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            normalized = self._normalized_valid_text()
            if normalized is not None:
                if self.lineEdit().text() != normalized:
                    self.lineEdit().setText(normalized)
                self.interpretText()
            event.ignore()
            return
        super().keyPressEvent(event)

    def stepBy(self, steps):
        normalized = self._normalized_valid_text()
        if normalized is not None:
            if self.lineEdit().text() != normalized:
                self.lineEdit().setText(normalized)
            self.interpretText()
        super().stepBy(steps)


class ValidatedDoubleSpinBox(QDoubleSpinBox):
    """Preserve invalid threshold text across focus loss and Enter, normalizing unitless GB inputs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLocale(QLocale.c())
        self.setGroupSeparatorShown(False)

    def _normalized_valid_text(self):
        raw = self.lineEdit().text().replace("\u3000", " ").strip(_INVISIBLE_EDGE_CHARS)
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:\s*[Gg][Bb])?", raw)
        if not match:
            return None
        number = match.group(1)
        if "." in number and len(number.split(".", 1)[1]) > self.decimals():
            return None
        value = float(number)
        if self.minimum() <= value <= self.maximum():
            return f"{number} GB"
        return None

    def _parsed_valid_value(self):
        normalized = self._normalized_valid_text()
        if normalized is None:
            return None
        return float(normalized[:-3])

    def hasAcceptableInput(self):
        return self._normalized_valid_text() is not None

    def focusOutEvent(self, event):
        normalized = self._normalized_valid_text()
        if normalized is not None:
            if self.lineEdit().text() != normalized:
                self.lineEdit().setText(normalized)
            super().focusOutEvent(event)
        else:
            QWidget.focusOutEvent(self, event)
            self.lineEdit().deselect()
            self.update()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            normalized = self._normalized_valid_text()
            if normalized is not None:
                if self.lineEdit().text() != normalized:
                    self.lineEdit().setText(normalized)
                self.interpretText()
            event.ignore()
            return
        super().keyPressEvent(event)

    def stepBy(self, steps):
        normalized = self._normalized_valid_text()
        if normalized is not None:
            if self.lineEdit().text() != normalized:
                self.lineEdit().setText(normalized)
            self.interpretText()
        super().stepBy(steps)


class NumberField(QFrame):
    """Native numeric editing with larger, accessible decrement/increment controls."""

    def __init__(self, spin, title):
        super().__init__()
        self.setProperty("kind", "numberField")
        self.spin = spin
        spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.UpDownArrows)
        spin.setAccessibleName(title)
        spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        spin.installEventFilter(self)
        self.setFocusProxy(spin)
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 3, 3, 3)
        row.setSpacing(3)
        row.addWidget(spin, 1)
        self.minus = QToolButton()
        self.plus = QToolButton()
        for button, label, step in ((self.minus, "减少", -1), (self.plus, "增加", 1)):
            button.setText("−" if step < 0 else "+")
            button.setProperty("kind", "stepper")
            button.setFixedSize(26, 26)
            button.setAccessibleName(label + title)
            button.setToolTip(label + title)
            button.setAutoRepeat(True)
            button.setAutoRepeatDelay(350)
            button.setAutoRepeatInterval(90)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.installEventFilter(self)
            button.clicked.connect(lambda checked=False, n=step: spin.stepBy(n))
            row.addWidget(button)
        spin.valueChanged.connect(self._update_buttons)
        spin.lineEdit().textChanged.connect(self._update_buttons)
        self._update_buttons()

    def _sync_focus(self):
        try:
            focused = self.isEnabled() and any(w.hasFocus() for w in (self.spin, self.minus, self.plus))
            if self.property("focused") != focused:
                self.setProperty("focused", focused)
                self.style().unpolish(self)
                self.style().polish(self)
        except RuntimeError:
            pass

    def _update_buttons(self):
        parsed = self.spin._parsed_valid_value() if hasattr(self.spin, "_parsed_valid_value") else None
        current = self.spin.value() if parsed is None else parsed
        can_dec = current > self.spin.minimum()
        can_inc = current < self.spin.maximum()
        if (not can_dec and self.minus.hasFocus()) or (not can_inc and self.plus.hasFocus()):
            self.spin.setFocus()
        self.minus.setEnabled(can_dec)
        self.plus.setEnabled(can_inc)

    def eventFilter(self, watched, event):
        if watched is self.spin and event.type() == QEvent.Type.Wheel and not self.spin.hasFocus():
            event.ignore()
            return True
        if event.type() == QEvent.Type.FocusIn:
            if self.isEnabled() and self.property("focused") != True:
                self.setProperty("focused", True)
                self.style().unpolish(self)
                self.style().polish(self)
        elif event.type() == QEvent.Type.FocusOut:
            QTimer.singleShot(0, self, self._sync_focus)
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            if not self.isEnabled():
                self.setProperty("focused", False)
                self.style().unpolish(self)
                self.style().polish(self)
            else:
                self._update_buttons()


class PasswordField(QFrame):
    """Password input with an inline reveal toggle that preserves outer focus framing."""

    def __init__(self, line_edit, title):
        super().__init__()
        self.setProperty("kind", "numberField")
        self.edit = line_edit
        line_edit.setAccessibleName(title)
        line_edit.installEventFilter(self)
        self.setFocusProxy(line_edit)
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 3, 3, 3)
        row.setSpacing(3)
        row.addWidget(line_edit, 1)
        self.toggle = QToolButton()
        self.toggle.setProperty("kind", "reveal")
        self.toggle.setText("显示")
        self.toggle.setCheckable(True)
        self.toggle.setFixedSize(44, 26)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setAccessibleName("显示或隐藏 OBS 密码")
        self.toggle.setToolTip("显示或隐藏密码")
        self.toggle.installEventFilter(self)
        self.toggle.toggled.connect(self._on_toggled)
        self.toggle.clicked.connect(self._refocus_after_click)
        row.addWidget(self.toggle)

    def _on_toggled(self, visible):
        self.edit.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self.toggle.setText("隐藏" if visible else "显示")

    def _refocus_after_click(self):
        # Preserve keyboard focus when the user tabbed to the reveal toggle and pressed Space;
        # otherwise pressing Space again to hide would type a space into the password.
        if self.isEnabled() and self.edit.isEnabled() and not self.toggle.hasFocus():
            self.edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _sync_focus(self):
        try:
            focused = self.isEnabled() and any(w.hasFocus() for w in (self.edit, self.toggle))
            if self.property("focused") != focused:
                self.setProperty("focused", focused)
                self.style().unpolish(self)
                self.style().polish(self)
        except RuntimeError:
            pass

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusIn:
            if self.isEnabled() and self.property("focused") != True:
                self.setProperty("focused", True)
                self.style().unpolish(self)
                self.style().polish(self)
        elif event.type() == QEvent.Type.FocusOut:
            QTimer.singleShot(0, self, self._sync_focus)
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self.setProperty("focused", False)
            self.style().unpolish(self)
            self.style().polish(self)


class ActivityDelegate(QStyledItemDelegate):
    """Structured event row with glowing semantic dot, tabular timestamp, and message."""

    ROLE_TIME = Qt.ItemDataRole.UserRole + 1
    ROLE_LEVEL = Qt.ItemDataRole.UserRole + 2
    ROLE_MESSAGE = Qt.ItemDataRole.UserRole + 3

    def __init__(self, owner, multiline=False, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.multiline = multiline
        self._time_font = QFont("Consolas", 9)
        self._body_font = QFont("Microsoft YaHei UI", 9)
        self._body_metrics = QFontMetrics(self._body_font)

    def sizeHint(self, option, index):
        if not self.multiline:
            return QSize(option.rect.width(), 24)
        parent_viewport_width = self.parent().viewport().width() if self.parent() else 0
        view_width = parent_viewport_width if parent_viewport_width > 0 else option.rect.width()
        text_width = max(160, view_width - 108)
        device = option.widget or self.parent()
        metrics = QFontMetrics(self._body_font, device) if device is not None else self._body_metrics
        bounds = metrics.boundingRect(
            QRect(0, 0, text_width, 2000),
            Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextWrapAnywhere,
            index.data(self.ROLE_MESSAGE) or "",
        )
        return QSize(view_width, max(32, bounds.height() + 16))

    def paint(self, painter, option, index):
        p = getattr(self.owner, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        stamp = index.data(self.ROLE_TIME) or ""
        level = index.data(self.ROLE_LEVEL) or "info"
        message = index.data(self.ROLE_MESSAGE) or ""
        dot_color = {
            "accent": p["accent"],
            "amber": p["amber"],
            "red": p["red"],
        }.get(level, p["disabled"])

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        row_rect = option.rect.adjusted(1, 1, -3, -1)
        if option.state & option.state.State_Selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 28) if dark else QColor(112, 96, 80, 28))
            painter.drawRoundedRect(QRectF(row_rect), 7, 7)
        elif option.state & option.state.State_MouseOver:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 16) if dark else QColor(112, 96, 80, 18))
            painter.drawRoundedRect(QRectF(row_rect), 7, 7)
        elif index.row() % 2 == 1 and self.multiline:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 10) if dark else QColor(112, 96, 80, 12))
            painter.drawRoundedRect(QRectF(row_rect), 7, 7)

        dot_y = row_rect.top() + (14 if self.multiline else row_rect.height() / 2)
        dot_c = QColor(dot_color)
        if level in ("accent", "amber", "red"):
            halo = QColor(dot_c.red(), dot_c.green(), dot_c.blue(), 64)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(QRectF(row_rect.left() + 5, dot_y - 5, 10, 10))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_c)
        painter.drawEllipse(QRectF(row_rect.left() + 7, dot_y - 3, 6, 6))

        painter.setFont(self._time_font)
        painter.setPen(QColor(p["muted"]))
        time_rect = QRect(row_rect.left() + 20, row_rect.top() + (5 if self.multiline else 0), 64, 18 if self.multiline else row_rect.height())
        painter.drawText(time_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, stamp)

        painter.setFont(self._body_font)
        text_color = p["red"] if level == "red" else p["amber"] if level == "amber" else p["text_secondary"]
        painter.setPen(QColor(text_color))
        msg_rect = QRect(row_rect.left() + 88, row_rect.top() + (5 if self.multiline else 0), max(20, row_rect.width() - 98), row_rect.height() - (10 if self.multiline else 0))
        if self.multiline:
            painter.drawText(msg_rect, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextWrapAnywhere, message)
        else:
            metrics = QFontMetrics(self._body_font, painter.device()) if painter.device() is not None else self._body_metrics
            elided = metrics.elidedText(message, Qt.TextElideMode.ElideRight, msg_rect.width())
            painter.drawText(msg_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
        painter.restore()


class GlassDialog(QDialog):
    """Dialog backed by the same ambient liquid-glass canvas as the main window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.backdrop = GlassBackdrop(lambda: parent, self, object_name="dialogCanvas")
        self.setMouseTracking(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.backdrop)
        self.body_layout = QVBoxLayout(self.backdrop)

    def refresh_backdrop(self):
        self.backdrop.invalidate()

    def hideEvent(self, event):
        self.backdrop.set_pointer_pos(None)
        self.backdrop.release_backdrops()
        super().hideEvent(event)

    def leaveEvent(self, event):
        self.backdrop.set_pointer_pos(None)
        super().leaveEvent(event)


class ActivityDialog(GlassDialog):
    """Resizable full activity log window that reflows wrapped rows on resize."""

    def __init__(self, parent, list_widget_getter):
        super().__init__(parent)
        self._list_widget_getter = list_widget_getter

    def _reflow(self):
        widget = self._list_widget_getter()
        if widget is not None:
            widget.doItemsLayout()

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self, self._reflow)

    def resizeEvent(self, event):
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "_finish_theme_transition"):
            parent._finish_theme_transition()
        super().resizeEvent(event)
        self._reflow()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            widget = self._list_widget_getter()
            if widget is not None and watched is widget.viewport():
                QTimer.singleShot(0, self, self._reflow)
        return super().eventFilter(watched, event)


class ThemeOverlay(QWidget):
    def __init__(self, parent, snapshot):
        super().__init__(parent)
        self.snapshot = snapshot
        self.opacity = 1.0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(parent.rect())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setOpacity(self.opacity)
        painter.drawPixmap(0, 0, self.snapshot)
