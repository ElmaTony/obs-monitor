from __future__ import annotations

import errno
import math
import queue
import random
import re
import sys
import threading
import webbrowser
from datetime import datetime

import qrcode
from PySide6.QtCore import (
    QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QIcon, QIconEngine, QImage, QKeySequence, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QRadialGradient, QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QComboBox,
    QDialog, QDoubleSpinBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QSpinBox, QStyledItemDelegate, QToolButton, QVBoxLayout, QWidget,
)

from instance_guard import SingleInstance
from obs_controller import LABELS, OBSController, OBSRequestError, format_size
from pairing import PairingIdentity
from platform_support import AudioPlayer, animations_enabled, clear_title_bar_cache, set_title_bar_theme
from remote_server import RemoteServer, lan_addresses
from settings import AppConfig, _INVISIBLE_EDGE_CHARS, is_local_obs_host, validate_obs_host
from version import VERSION

WINDOW_WIDTH = 840
WINDOW_HEIGHT = 560
MAX_ACTIVITY_ENTRIES = 300

PALETTES = {
    "light": dict(
        bg="#f2ede6",
        bg_deep="#e7dfd4",
        surface="#fffdf9",
        surface_alt="#f7f2eb",
        subtle="#eae2d7",
        line="#dfd6ca",
        line_strong="#c9beb0",
        text="#1d1916",
        text_secondary="#463f39",
        muted="#73685e",
        primary="#df5b35",
        primary_hover="#cf4d28",
        on_primary="#ffffff",
        primary_soft="#fceae3",
        accent="#266fa1",
        soft="#e4eff7",
        accent_bg="#e4eff7",
        red="#cf3746",
        red_bg="#fce9ec",
        amber="#b36b11",
        amber_bg="#fbf0dc",
        disabled="#9f958a",
        disabled_icon="#84796e",
        qr_bg="#ffffff",
        qr_fg="#1d1916",
        glass_fill=(255, 253, 250, 186),
        glass_fill_low=(255, 252, 248, 166),
        glass_rim_top=(255, 255, 255, 232),
        glass_rim_mid=(255, 255, 255, 112),
        glass_rim_bottom=(128, 110, 92, 42),
        glass_sheen_top=(255, 255, 255, 108),
        glass_sheen_bottom=(255, 248, 240, 26),
        glass_spot=(255, 255, 255, 104),
        shadow_far=(64, 46, 30, 14),
        shadow_near=(64, 46, 30, 10),
        inset_fill=(255, 252, 247, 138),
        inset_shadow=(78, 60, 44, 14),
        inset_border=(112, 96, 80, 30),
        inset_highlight=(255, 255, 255, 188),
        orb_a=(242, 168, 136, 76),
        orb_b=(150, 198, 236, 78),
        orb_c=(244, 210, 164, 72),
        orb_d=(228, 186, 174, 62),
        orb_live=(228, 78, 96, 48),
        orb_paused=(228, 160, 52, 46),
        orb_ready=(66, 148, 214, 42),
        noise_alpha=3,
    ),
    "dark": dict(
        bg="#121110",
        bg_deep="#0b0a09",
        surface="#1c1a18",
        surface_alt="#131211",
        subtle="#272421",
        line="#34302c",
        line_strong="#4d4741",
        text="#f5f1ea",
        text_secondary="#d6cfc5",
        muted="#a69e94",
        primary="#f38057",
        primary_hover="#f79470",
        on_primary="#fff6f1",
        primary_soft="#3c2319",
        accent="#7ec0f2",
        soft="#1a2c3c",
        accent_bg="#1a2c3c",
        red="#ff5a74",
        red_bg="#3f1a22",
        amber="#f3c064",
        amber_bg="#3c2e16",
        disabled="#6c665f",
        disabled_icon="#787169",
        qr_bg="#f2ece4",
        qr_fg="#121110",
        glass_fill=(28, 25, 22, 134),
        glass_fill_low=(24, 21, 19, 118),
        glass_rim_top=(255, 240, 224, 34),
        glass_rim_mid=(255, 240, 224, 14),
        glass_rim_bottom=(255, 220, 196, 16),
        glass_sheen_top=(255, 245, 235, 16),
        glass_sheen_bottom=(255, 224, 200, 6),
        glass_spot=(255, 242, 228, 22),
        shadow_far=(0, 0, 0, 132),
        shadow_near=(0, 0, 0, 96),
        inset_fill=(10, 9, 8, 128),
        inset_shadow=(0, 0, 0, 98),
        inset_border=(245, 230, 214, 20),
        inset_highlight=(245, 230, 214, 10),
        orb_a=(198, 86, 48, 86),
        orb_b=(46, 112, 180, 78),
        orb_c=(126, 80, 58, 62),
        orb_d=(78, 46, 52, 64),
        orb_live=(255, 72, 102, 66),
        orb_paused=(244, 190, 82, 54),
        orb_ready=(110, 180, 238, 52),
        noise_alpha=5,
    ),
}

_validate_obs_host = validate_obs_host
_ICON_CACHE = {}
_NOISE_CACHE = {}


def _format_threshold_gb(value):
    return f"{float(value):.1f}".rstrip("0").rstrip(".")


def _format_remote_bind_error(port, exc):
    winerr = getattr(exc, "winerror", None)
    err = getattr(exc, "errno", None)
    if winerr == 10048 or err == errno.EADDRINUSE:
        return f"手机网页端口 {port} 已被其他程序占用，请更换端口后重试"
    if winerr == 10013 or err == errno.EACCES:
        return f"无法监听端口 {port}（权限不足或被系统保留），请更换其他端口"
    return str(exc)


def _rgba(value):
    return QColor(*value)


def _noise_tile(alpha):
    has_app = QApplication.instance() is not None
    cache_key = (alpha, has_app)
    cached = _NOISE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    rng = random.Random(20261219)
    size = 64
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    for y in range(size):
        for x in range(size):
            shade = 255 if rng.random() > 0.5 else 0
            strength = int(alpha * (0.45 + 0.55 * rng.random()))
            color = QColor(shade, shade, shade, strength)
            image.setPixelColor(x, y, color)
    tile = QPixmap.fromImage(image) if has_app else image
    _NOISE_CACHE[cache_key] = tile
    return tile


def _blur_pixmap(source, passes=3):
    """Fast multi-stage optical Gaussian approximation returning a lightweight DPR-1 frost map."""
    if source.isNull():
        return source
    dpr = max(1.0, float(source.devicePixelRatio()))
    w = max(1, int(round(source.width() / dpr)))
    h = max(1, int(round(source.height() / dpr)))
    if w < 16 or h < 16:
        return source
    current = source
    scales = (4, 8, 12) if passes >= 3 else (4, 8)
    for divisor in scales:
        tw = max(12, w // divisor)
        th = max(12, h // divisor)
        current = current.scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    # Output compact smooth map (half logical resolution) to cut memory/CPU overhead while staying creamy.
    out = current.scaled(max(24, w // 2), max(24, h // 2), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(1.0)
    return out


def _paint_ambient_backdrop(painter, width, height, p, phase=0.0, state_mode=None):
    """Render warm liquid-glass ambient backdrop anchored cleanly near PALETTES[theme]['bg'] at (0,0)."""
    base = QLinearGradient(0, 0, width, height)
    base.setColorAt(0.0, QColor(p["bg"]))
    base.setColorAt(1.0, QColor(p["bg_deep"]))
    painter.fillRect(0, 0, width, height, base)

    drift_x = math.sin(phase) * width * 0.045
    drift_y = math.cos(phase * 0.85) * height * 0.040
    drift_x2 = math.cos(phase * 0.7) * width * 0.040
    drift_y2 = math.sin(phase * 0.9) * height * 0.036

    orbs = (
        (width * 0.24 + drift_x, height * 0.22 + drift_y, max(width, height) * 0.44, p["orb_a"]),
        (width * 0.82 + drift_x2, height * 0.28 - drift_y2, max(width, height) * 0.46, p["orb_b"]),
        (width * 0.22 - drift_x2, height * 0.84 - drift_y, max(width, height) * 0.42, p["orb_c"]),
        (width * 0.80 - drift_x, height * 0.82 + drift_y2, max(width, height) * 0.40, p["orb_d"]),
    )
    for cx, cy, radius, rgba in orbs:
        grad = QRadialGradient(QPointF(cx, cy), radius)
        c0 = _rgba(rgba)
        c1 = QColor(c0.red(), c0.green(), c0.blue(), int(c0.alpha() * 0.42))
        c2 = QColor(c0.red(), c0.green(), c0.blue(), 0)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.48, c1)
        grad.setColorAt(1.0, c2)
        painter.fillRect(0, 0, width, height, grad)

    if state_mode in ("live", "paused", "ready"):
        state_rgba = p["orb_" + state_mode]
        sgrad = QRadialGradient(QPointF(width * 0.36 + drift_x * 0.5, height * 0.16), max(width, height) * 0.46)
        sc0 = _rgba(state_rgba)
        sgrad.setColorAt(0.0, sc0)
        sgrad.setColorAt(0.55, QColor(sc0.red(), sc0.green(), sc0.blue(), int(sc0.alpha() * 0.32)))
        sgrad.setColorAt(1.0, QColor(sc0.red(), sc0.green(), sc0.blue(), 0))
        painter.fillRect(0, 0, width, height, sgrad)

    # Subtle optical grain suppresses 8-bit gradient banding.
    tile = _noise_tile(p["noise_alpha"])
    painter.drawTiledPixmap(0, 0, width, height, tile if isinstance(tile, QPixmap) else QPixmap.fromImage(tile))


def _paint_card_shadow(painter, rect, radius, p):
    """Draw multi-stop spatial elevation shadow beneath a floating glass surface."""
    far_c = _rgba(p["shadow_far"])
    near_c = _rgba(p["shadow_near"])
    for pad, dy, alpha_scale, color in (
        (14.0, 9.0, 0.24, far_c),
        (9.0, 6.0, 0.38, far_c),
        (5.0, 3.5, 0.56, far_c),
        (2.0, 1.5, 0.72, near_c),
    ):
        r = rect.adjusted(-pad, -pad * 0.55 + dy, pad, pad * 0.95 + dy)
        c = QColor(color.red(), color.green(), color.blue(), int(color.alpha() * alpha_scale))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(c)
        painter.drawRoundedRect(r, radius + pad * 0.55, radius + pad * 0.55)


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

    def set_pointer_pos(self, pos):
        self._pointer_pos = pos
        for widget in list(self._glass_cards):
            try:
                if widget.isVisible():
                    widget.update()
            except RuntimeError:
                self._glass_cards.remove(widget)

    def pointer_pos(self):
        return self._pointer_pos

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
        # Pure ambient gradients render identically at DPR 1.0, cutting memory/CPU overhead by 4x+ on HiDPI.
        raw = QPixmap(w, h)
        raw.fill(QColor(p["bg"]))
        painter = QPainter(raw)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_ambient_backdrop(painter, w, h, p, self._phase, self._state_mode)
        painter.end()
        blurred = _blur_pixmap(raw, passes=3)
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

        # Inner top depth gradient painted via fillPath for silky anti-aliased corners.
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

    def set_visual_colors(self, chunk_hex, track_rgba, highlight_rgba):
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
            # Specular top strip clipped cleanly to the rounded capsule fill.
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
        if animate and self.isVisible() and animations_enabled() and abs(self._position - target) > 0.01:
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

        # Sliding elevated glass capsule pill beneath buttons.
        slot_w = float(self.SLOT_WIDTH)
        x = 3.0 + self._position * (slot_w + 2.0)
        pill = QRectF(x, 3.0, slot_w, max(16.0, self.height() - 6.0))
        # Subtle elevation shadow.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 82 if dark else 22))
        painter.drawRoundedRect(pill.adjusted(0, 1.2, 0, 1.2), 7.5, 7.5)
        # Pill glass fill & warm subtle highlight rim.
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


def _draw_vector_icon(painter, name, color, rect):
    """Draw crisp vector icons directly onto a 24x24 virtual canvas without Fusion graying."""
    w, h = float(rect.width()), float(rect.height())
    if w <= 0 or h <= 0:
        return
    side = min(w, h)
    ox = rect.left() + (w - side) * 0.5
    oy = rect.top() + (h - side) * 0.5
    qcolor = QColor(color)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(ox, oy)
    painter.scale(side / 24.0, side / 24.0)
    if name == "logo":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawEllipse(QRectF(5.5, 5.5, 13.0, 13.0))
    elif name == "start":
        ring = QColor(qcolor)
        ring.setAlphaF(qcolor.alphaF() * 0.58)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawEllipse(QPointF(12.0, 12.0), 8.2, 8.2)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawEllipse(QPointF(12.0, 12.0), 4.9, 4.9)
    elif name == "stop":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawRoundedRect(QRectF(5.4, 5.4, 13.2, 13.2), 3.0, 3.0)
    elif name == "pause":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawRoundedRect(QRectF(5.6, 4.6, 4.6, 14.8), 1.6, 1.6)
        painter.drawRoundedRect(QRectF(13.8, 4.6, 4.6, 14.8), 1.6, 1.6)
    elif name == "resume":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        path = QPainterPath()
        path.moveTo(7.0, 6.2)
        path.quadTo(7.0, 4.6, 8.5, 5.4)
        path.lineTo(18.0, 10.6)
        path.quadTo(19.5, 12.0, 18.0, 13.4)
        path.lineTo(8.5, 18.6)
        path.quadTo(7.0, 19.4, 7.0, 17.8)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "check":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(qcolor, 2.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawLine(QPointF(4.8, 12.5), QPointF(9.8, 17.5))
        painter.drawLine(QPointF(9.8, 17.5), QPointF(19.4, 7.1))
    elif name == "sun":
        painter.setBrush(qcolor)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(12.0, 12.0), 4.2, 4.2)
        painter.setPen(QPen(qcolor, 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for i in range(8):
            painter.save()
            painter.translate(12.0, 12.0)
            painter.rotate(i * 45)
            painter.drawLine(QPointF(0.0, -6.8), QPointF(0.0, -9.8))
            painter.restore()
    elif name == "moon":
        painter.setBrush(qcolor)
        painter.setPen(Qt.PenStyle.NoPen)
        outer = QPainterPath()
        outer.addEllipse(QPointF(11.6, 12.4), 7.8, 7.8)
        cut = QPainterPath()
        cut.addEllipse(QPointF(15.2, 8.8), 6.2, 6.2)
        painter.drawPath(outer.subtracted(cut))
        star = QPainterPath()
        sx, sy, sr = 18.0, 5.8, 2.4
        star.moveTo(sx, sy - sr)
        star.quadTo(sx, sy, sx + sr, sy)
        star.quadTo(sx, sy, sx, sy + sr)
        star.quadTo(sx, sy, sx - sr, sy)
        star.quadTo(sx, sy, sx, sy - sr)
        painter.drawPath(star)
    elif name == "settings":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(qcolor, 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawEllipse(QPointF(12.0, 12.0), 4.5, 4.5)
        painter.setPen(QPen(qcolor, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for i in range(6):
            painter.save()
            painter.translate(12.0, 12.0)
            painter.rotate(i * 60)
            painter.drawLine(QPointF(0.0, -6.4), QPointF(0.0, -9.4))
            painter.restore()
    elif name == "copy":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(qcolor, 1.95, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawRoundedRect(QRectF(8.6, 8.2, 10.8, 12.2), 2.3, 2.3)
        back = QPainterPath()
        back.moveTo(5.6, 15.2)
        back.lineTo(5.6, 5.6)
        back.quadTo(5.6, 4.2, 7.0, 4.2)
        back.lineTo(15.2, 4.2)
        painter.drawPath(back)
    painter.restore()


class _VectorIconEngine(QIconEngine):
    """Real-time vector icon engine that avoids non-integer DPI blur and Fusion disabled dimming."""

    def __init__(self, name, color):
        super().__init__()
        self._name = name
        self._color = str(color)

    def clone(self):
        return _VectorIconEngine(self._name, self._color)

    def paint(self, painter, rect, mode, state):
        # Intentionally ignore QIcon.Mode.Disabled so buttons stay crisp with our semantic colors.
        _draw_vector_icon(painter, self._name, self._color, QRectF(rect))

    def pixmap(self, size, mode, state):
        w = max(1, size.width())
        h = max(1, size.height())
        scale = 3
        pm = QPixmap(w * scale, h * scale)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        _draw_vector_icon(painter, self._name, self._color, QRectF(0, 0, w * scale, h * scale))
        painter.end()
        pm.setDevicePixelRatio(scale)
        return pm


def icon(name, color, size=22):
    app = QApplication.instance()
    key = (name, str(color), size)
    if app is not None and key in _ICON_CACHE:
        return _ICON_CACHE[key]
    result = QIcon(_VectorIconEngine(name, color))
    if app is not None:
        _ICON_CACHE[key] = result
    return result


def app_icon():
    """Multi-size rounded coral brand icon for window title bars and the Windows taskbar."""
    app = QApplication.instance()
    key = ("__app_icon__", "", 0)
    if app is not None and key in _ICON_CACHE:
        return _ICON_CACHE[key]
    result = QIcon()
    for sz in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(sz, sz)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pad = max(0.75, sz * 0.04)
        rect = QRectF(pad, pad, sz - pad * 2, sz - pad * 2)
        path = QPainterPath()
        path.addRoundedRect(rect, sz * 0.27, sz * 0.27)
        grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        grad.setColorAt(0.0, QColor("#e55e36"))
        grad.setColorAt(1.0, QColor("#c84420"))
        painter.fillPath(path, grad)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(156, 46, 18, 82), max(1.0, sz / 32.0)))
        painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QPointF(sz * 0.5, sz * 0.5), sz * 0.18, sz * 0.18)
        painter.end()
        result.addPixmap(pm)
    if app is not None:
        _ICON_CACHE[key] = result
    return result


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
        if self.isVisible() and animations_enabled():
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
    """Preserve invalid user text across focus loss so save validation never silently reverts it."""

    def _normalized_valid_text(self):
        raw = self.lineEdit().text().strip(_INVISIBLE_EDGE_CHARS)
        if raw.isascii() and raw.isdigit():
            value = int(raw)
            if self.minimum() <= value <= self.maximum():
                return str(value)
        return None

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

    def stepBy(self, steps):
        normalized = self._normalized_valid_text()
        if normalized is not None and self.lineEdit().text() != normalized:
            self.lineEdit().setText(normalized)
        super().stepBy(steps)


class ValidatedDoubleSpinBox(QDoubleSpinBox):
    """Preserve invalid threshold text across focus loss and normalize unitless GB inputs."""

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
        can_dec = self.spin.value() > self.spin.minimum()
        can_inc = self.spin.value() < self.spin.maximum()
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
        if self.isEnabled() and self.edit.isEnabled():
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

    def mouseMoveEvent(self, event):
        self.backdrop.set_pointer_pos(self.backdrop.mapFrom(self, event.position().toPoint()))
        super().mouseMoveEvent(event)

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


class MonitorApp(QMainWindow):
    addresses_ready = Signal(object)

    def __init__(self, config=None, controller=None, start_services=True, player=None):
        super().__init__()
        self.config = config or (controller.config if controller is not None else AppConfig.load())
        self.events = queue.Queue()
        self.controller = controller or OBSController(self.config, self._on_event)
        self.controller.on_event = self._on_event
        self._player_injected = player is not None
        self.player = player
        if self.player is None:
            try:
                self.player = AudioPlayer()
            except OSError as exc:
                self.events.put(("error", f"提示音初始化失败：{exc}"))
        self.remote = None
        self.pairing_identity = None
        self.closed = self._busy = False
        self._pending_action = None
        self.settings_window = None
        self.help_window = None
        self.activity_window = None
        self._activity_dialog_list = None
        self._activity_dialog_count = None
        self._activity_dialog_empty = None
        self._activity_dialog_copy = None
        self._activity_dialog_copy_timer = None
        self._activity_dialog_clear = None
        self.activity_entries = []
        self._known_addresses = []
        self._address_probe_running = False
        self._address_probed = False
        self._address_manually_selected = False
        self._remote_error = ""
        self.addresses_ready.connect(self._on_addresses_ready)
        self._theme_animation = None
        self._theme_overlays = []
        self._title_colors = None
        self._style_cache = {}
        self._qr_cache = (None, None)
        self._last_remote_endpoint = None
        self._copy_confirmed = False
        self._ambient_phase = 0.0
        self._ambient_mode = "offline"
        self._last_pointer_points = {}
        self._copy_link_timer = QTimer(self)
        self._copy_link_timer.setSingleShot(True)
        self._copy_link_timer.timeout.connect(self._reset_copy_link_feedback)
        self._reconnect_cooling = False
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._clear_reconnect_cooldown)
        self._ambient_timer = QTimer(self)
        self._ambient_timer.timeout.connect(self._step_ambient)
        self.setWindowTitle("OBS Monitor · 录制工作台")
        self.setWindowIcon(app_icon())
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self._build_ui()
        self._apply_fixed_window_size()
        self.apply_theme(self.config.theme, save=False)
        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(120)
        self.network_timer = QTimer(self)
        self.network_timer.timeout.connect(self._request_address_refresh)
        self.network_timer.start(5000)
        if animations_enabled():
            self._ambient_timer.start(180)
        if start_services:
            self.controller.start()
            self._start_remote()
            QTimer.singleShot(0, self.show_first_run_help)
        self._log("欢迎使用 OBS Monitor，打开 OBS 后会自动连接。", level="info")
        self._tick()

    def _step_ambient(self):
        if self.closed or not self.isVisible() or self.isMinimized() or not animations_enabled():
            return
        self._ambient_phase = (self._ambient_phase + 0.036) % (math.pi * 2.0)
        self.workspace.set_ambient_state(phase=self._ambient_phase)
        for dlg in (self.settings_window, self.activity_window, self.help_window):
            if isinstance(dlg, GlassDialog) and dlg.isVisible():
                dlg.backdrop.set_ambient_state(phase=self._ambient_phase)

    def _apply_fixed_window_size(self, available=None):
        if available is None:
            screen = QApplication.primaryScreen()
            available = screen.availableGeometry() if screen else None
        width, height = WINDOW_WIDTH, WINDOW_HEIGHT
        if available is not None and available.width() > 0 and available.height() > 0:
            width = min(WINDOW_WIDTH, max(760, available.width() - 32))
            height = min(WINDOW_HEIGHT, max(500, available.height() - 32))
        self.setFixedSize(width, height)

    def _build_ui(self):
        root = self.workspace = GlassBackdrop(lambda: self, self, object_name="workspace")
        self.setCentralWidget(root)
        page = QVBoxLayout(root)
        page.setContentsMargins(20, 14, 20, 12)
        page.setSpacing(10)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)
        self.brand_mark = BrandMark()
        header.addWidget(self.brand_mark)
        brand = QVBoxLayout()
        brand.setSpacing(0)
        brand.addWidget(text("OBS Monitor", "brand"))
        brand.addWidget(text("录制控制台", "small"))
        header.addLayout(brand)
        header.addStretch()

        self.connection_label = text("●  正在连接", "badge")
        self.connection_label.setFixedHeight(27)
        header.addWidget(self.connection_label)

        self.reconnect_button = QPushButton("重连")
        self.reconnect_button.setProperty("kind", "quiet")
        self.reconnect_button.setFixedHeight(27)
        self.reconnect_button.setAccessibleName("重新连接 OBS")
        self.reconnect_button.setToolTip("立即重新连接 OBS WebSocket")
        self.reconnect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reconnect_button.clicked.connect(self.reconnect_obs)
        header.addWidget(self.reconnect_button)

        self.theme_bar = SegmentedThemeBar()
        self.theme_buttons = self.theme_bar.buttons
        for theme, button in self.theme_buttons.items():
            button.setIconSize(QSize(15, 15))
            button.clicked.connect(lambda checked=False, value=theme: self.apply_theme(value))
        header.addWidget(self.theme_bar)

        self.settings_button = QPushButton("设置")
        self.settings_button.setProperty("kind", "quiet")
        self.settings_button.setIconSize(QSize(15, 15))
        self.settings_button.setFixedHeight(31)
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.clicked.connect(self.open_settings)
        header.addWidget(self.settings_button)

        help_button = QPushButton("?")
        help_button.setFixedSize(30, 31)
        help_button.setProperty("kind", "quiet")
        help_button.setAccessibleName("使用说明")
        help_button.setToolTip("使用说明")
        help_button.setCursor(Qt.CursorShape.PointingHandCursor)
        help_button.clicked.connect(self.show_help)
        header.addWidget(help_button)
        page.addLayout(header)

        # Two balanced columns
        columns = QHBoxLayout()
        columns.setSpacing(14)
        left = QVBoxLayout()
        left.setSpacing(12)
        right_widget = QWidget()
        right_widget.setFixedWidth(246)
        right = QVBoxLayout(right_widget)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(12)

        # Left Card 1: Current Session
        hero, layout = card((20, 14, 20, 14), 7, radius=20)
        hero.setObjectName("sessionCard")
        hero.setFixedHeight(184)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        heading.addWidget(text("当前录制", "eyebrow"))
        heading.addStretch()
        self.state_label = text("●  等待连接", "badge")
        self.state_label.setFixedHeight(24)
        heading.addWidget(self.state_label)
        layout.addLayout(heading)

        metrics = QHBoxLayout()
        metrics.setSpacing(16)
        clock_col = QVBoxLayout()
        clock_col.setSpacing(2)
        self.clock_label = text("00:00:00", "clock")
        self.clock_caption = text("录制时长", "muted")
        clock_col.addWidget(self.clock_label)
        clock_col.addWidget(self.clock_caption)
        metrics.addLayout(clock_col, 3)

        size_panel = GlassInset(radius=14)
        size_col = QVBoxLayout(size_panel)
        size_col.setContentsMargins(14, 9, 14, 9)
        size_col.setSpacing(2)
        size_col.addWidget(text("实时输出大小", "small"))
        self.size_label = text("—", "metric")
        self.size_label.setToolTip("OBS 的原始累计输出字节数；录制文件显示 0 KB 时仍能更新。")
        self.size_exact_label = text("尚未收到 OBS 数据", "small")
        size_col.addWidget(self.size_label)
        size_col.addWidget(self.size_exact_label)
        metrics.addWidget(size_panel, 2)
        layout.addLayout(metrics)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)

        limit_head = QHBoxLayout()
        limit_head.setSpacing(8)
        self.limit_label = text("从 OBS 直接读取", "small")
        limit_head.addWidget(self.limit_label, 1)
        self.threshold_label = text("提醒于 2 GB · 每次一次", "pill")
        limit_head.addWidget(self.threshold_label)
        layout.addLayout(limit_head)

        self.progress = GlassProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        layout.addWidget(self.progress)
        left.addWidget(hero)

        # Left Card 2: Recording Controls
        control, layout = card((18, 11, 18, 12), 8, radius=18)
        control.setFixedHeight(88)
        heading = QHBoxLayout()
        heading.addWidget(text("录制控制", "section"))
        heading.addStretch()
        self.command_label = text("OBS 确认后生效", "small")
        heading.addWidget(self.command_label)
        layout.addLayout(heading)
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.action_buttons = {}
        for action, title in (("start", "开始"), ("pause", "暂停"), ("resume", "继续"), ("stop", "结束")):
            button = QPushButton(title)
            button.setProperty("kind", "action")
            button.setProperty("action", action)
            button.setProperty("pending", "false")
            button.setAccessibleName(LABELS[action])
            button.setToolTip(LABELS[action])
            button.setIconSize(QSize(15, 15))
            button.setFixedHeight(40)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda checked=False, value=action: self.perform(value))
            controls.addWidget(button, 1)
            self.action_buttons[action] = button
        layout.addLayout(controls)
        left.addWidget(control)

        # Left Card 3: Structured Activity Feed
        activity, layout = card((16, 10, 16, 8), 6, radius=18, elevation="low")
        activity.setMinimumHeight(132)
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(text("活动记录", "section"))
        self.activity_count_label = text("0 条", "pill")
        row.addWidget(self.activity_count_label)
        row.addStretch()
        self.activity_all_button = QPushButton("查看全部")
        self.activity_all_button.setProperty("kind", "inline")
        self.activity_all_button.setFixedHeight(22)
        self.activity_all_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.activity_all_button.clicked.connect(self.open_activity_log)
        row.addWidget(self.activity_all_button)
        self.activity_clear_button = QPushButton("清空")
        self.activity_clear_button.setProperty("kind", "inline")
        self.activity_clear_button.setFixedHeight(22)
        self.activity_clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.activity_clear_button.clicked.connect(self.clear_activity_log)
        row.addWidget(self.activity_clear_button)
        layout.addLayout(row)

        self.activity_list = QListWidget()
        self.activity_list.setObjectName("activityList")
        self.activity_list.setFrameShape(QFrame.Shape.NoFrame)
        self.activity_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.activity_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.activity_list.setMouseTracking(True)
        self.activity_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.activity_list.setItemDelegate(ActivityDelegate(self, multiline=False, parent=self.activity_list))
        self.activity_list.itemDoubleClicked.connect(lambda *_: self.open_activity_log())
        self.activity_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.activity_list.customContextMenuRequested.connect(lambda pos: self._show_activity_menu(self.activity_list, pos, in_dialog=False))
        self._install_activity_copy_shortcut(self.activity_list)
        open_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Return), self.activity_list)
        open_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        open_shortcut.activated.connect(self.open_activity_log)
        open_enter_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Enter), self.activity_list)
        open_enter_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        open_enter_shortcut.activated.connect(self.open_activity_log)
        layout.addWidget(self.activity_list, 1)

        self.activity_empty_label = text("暂无活动记录", "small")
        self.activity_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.activity_empty_label.hide()
        layout.addWidget(self.activity_empty_label, 1)
        left.addWidget(activity, 1)

        # Right Card 1: Mobile Remote
        mobile, layout = card((16, 14, 16, 14), 8, radius=20)
        mobile.setFixedHeight(278)
        row = QHBoxLayout()
        row.addWidget(text("手机遥控", "section"))
        row.addStretch()
        self.mobile_status = text("准备中", "pill")
        row.addWidget(self.mobile_status)
        layout.addLayout(row)

        qr_holder = QHBoxLayout()
        qr_holder.setContentsMargins(0, 2, 0, 2)
        qr_holder.addStretch()
        self.qr_label = QRCodeWidget("手机遥控未启动")
        qr_holder.addWidget(self.qr_label)
        qr_holder.addStretch()
        layout.addLayout(qr_holder)
        layout.addSpacing(2)

        hint = text("同一局域网 · 扫码或复制链接", "small")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)

        self.address_combo = GlassComboBox()
        self.address_combo.setFixedHeight(30)
        self.address_combo.activated.connect(self._select_network_address)
        self.address_combo.currentIndexChanged.connect(self._select_network_address)
        self.address_combo.currentTextChanged.connect(self._refresh_qr)
        layout.addWidget(self.address_combo)

        self.copy_button = QPushButton("复制链接")
        self.copy_button.setFixedHeight(32)
        self.copy_button.setIconSize(QSize(15, 15))
        self.copy_button.setProperty("kind", "secondary")
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.clicked.connect(self.copy_link)
        self.open_button = QPushButton("预览")
        self.open_button.setProperty("kind", "outline")
        self.open_button.setFixedSize(62, 32)
        self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_button.clicked.connect(self.open_remote)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        buttons.addWidget(self.copy_button, 1)
        buttons.addWidget(self.open_button)
        layout.addLayout(buttons)
        right.addWidget(mobile)

        # Right Card 2: Operation Sounds
        sound, layout = card((16, 12, 16, 12), 6, radius=18, elevation="low")
        sound.setMinimumHeight(160)
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(text("操作提示音", "section"))
        self.sound_muted_label = text("已静音", "pill")
        self.sound_muted_label.setVisible(not self.config.sound_enabled)
        row.addWidget(self.sound_muted_label)
        row.addStretch()
        self.sound_switch = ToggleSwitch()
        self.sound_switch.setObjectName("masterSwitch")
        self.sound_switch.setAccessibleName("操作提示音总开关")
        self.sound_switch.setChecked(self.config.sound_enabled)
        self.sound_switch.toggled.connect(self._toggle_sound)
        self.sound_switch.setToolTip("四种操作成功后，在电脑播放提示音")
        row.addWidget(self.sound_switch)
        layout.addLayout(row)

        sound_divider = QFrame()
        sound_divider.setObjectName("divider")
        sound_divider.setFixedHeight(1)
        layout.addWidget(sound_divider)

        self.sound_vars = {}
        self.preview_buttons = {}
        for action, title in (("start", "开始录制"), ("pause", "暂停录制"), ("resume", "继续录制"), ("stop", "结束录制")):
            row = QHBoxLayout()
            row.setSpacing(6)
            item = ChoiceCheck(title)
            item.setFixedHeight(24)
            item.setChecked(self.config.sound_actions[action])
            item.set_dimmed(not self.config.sound_enabled)
            item.toggled.connect(self._save_sound_actions)
            self.sound_vars[action] = item
            row.addWidget(item, 1)
            preview = QToolButton()
            preview.setProperty("kind", "preview")
            preview.setToolTip(f"试听{title}提示音")
            preview.setAccessibleName(f"试听{title}提示音")
            preview.setIconSize(QSize(12, 12))
            preview.setFixedSize(26, 22)
            preview.setCursor(Qt.CursorShape.PointingHandCursor)
            preview.clicked.connect(lambda checked=False, value=action: self._preview(value))
            self.preview_buttons[action] = preview
            row.addWidget(preview)
            layout.addLayout(row)
        layout.addStretch()
        right.addWidget(sound, 1)

        columns.addLayout(left, 1)
        columns.addWidget(right_widget)
        page.addLayout(columns, 1)

        # Footer
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.status_bar = text("正在连接 OBS…", "small")
        footer.addWidget(self.status_bar, 1)
        footer.addWidget(text(f"OBS MONITOR  ·  v{VERSION}", "small"))
        page.addLayout(footer)

    def _set_cached_style(self, key, widget, stylesheet):
        if self._style_cache.get(key) != stylesheet:
            self._style_cache[key] = stylesheet
            widget.setStyleSheet(stylesheet)

    @staticmethod
    def _set_label_text(label, value):
        if label.text() != value:
            label.setText(value)

    def _update_copy_icon(self):
        p = getattr(self, "palette_values", PALETTES["light"])
        color = p["primary"] if self.copy_button.isEnabled() else p["disabled_icon"]
        name = "check" if (self._copy_confirmed and self.copy_button.isEnabled()) else "copy"
        self.copy_button.setIcon(icon(name, color, 15))

    def _action_icon_color(self, action, enabled, p):
        if not enabled:
            if self._pending_action == action:
                return {"start": p["primary"], "pause": p["amber"], "resume": p["accent"], "stop": p["red"]}[action]
            return p["disabled_icon"]
        if action == "start":
            return p["on_primary"]
        if action == "stop":
            return p["red"]
        if action == "pause":
            return p["amber"]
        return p["accent"]

    def apply_theme(self, theme, save=True):
        if self.closed or theme not in PALETTES:
            return
        if getattr(self, "palette_values", None) is PALETTES[theme] and self.config.theme == theme:
            for name, button in self.theme_buttons.items():
                button.setChecked(name == theme)
            self.theme_bar.set_active_theme(theme, animate=False)
            return
        if save:
            try:
                self.controller.set_theme(theme)
            except OSError as exc:
                self._log(f"主题保存失败：{exc}", level="red")
                for name, button in self.theme_buttons.items():
                    button.setChecked(name == self.config.theme)
                self.theme_bar.set_active_theme(self.config.theme, animate=False)
                return
        else:
            self.config.theme = theme
        previous = getattr(self, "palette_values", None)
        snapshots = []
        if previous is not PALETTES[theme] and previous and self.isVisible() and animations_enabled():
            for target in (self.centralWidget(), self.settings_window, self.activity_window, self.help_window):
                if target and target.isVisible() and not target.isMinimized():
                    snapshots.append((target, target.grab()))
        start_colors = self._title_colors or previous
        self._finish_theme_transition(settle=False)
        p = self.palette_values = PALETTES[theme]
        dark = theme == "dark"
        self._style_cache.clear()
        if QApplication.platformName() == "windows":
            QApplication.instance().styleHints().setColorScheme(
                Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light
            )
        # Use warm solid/low-contrast charcoal tones in dark mode to eliminate white fringe on rounded borders.
        glass_ctrl = "#262320" if dark else "rgba(255,254,251,0.82)"
        glass_ctrl_hover = "#322e29" if dark else "rgba(255,254,251,0.96)"
        glass_field = "#151311" if dark else "rgba(255,253,249,0.78)"
        glass_disabled = "#1d1a18" if dark else "rgba(120,104,88,0.08)"
        glass_line = "#3f3934" if dark else "rgba(112,96,80,0.18)"
        glass_line_strong = "#5c544c" if dark else "rgba(112,96,80,0.32)"
        pill_bg = "#211e1b" if dark else "rgba(255,253,249,0.78)"
        divider_bg = "rgba(245,232,218,0.09)" if dark else "rgba(112,96,80,0.14)"
        start_bg = (
            "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #3a2219,stop:1 #2b1913)"
            if dark
            else "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #f0764d,stop:1 #dc5530)"
        )
        start_hover = (
            "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #482a1f,stop:1 #361f17)"
            if dark
            else "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #e56a41,stop:1 #cb4a26)"
        )
        danger_hover_bg = "#381c22" if dark else "rgba(207,55,70,0.08)"
        danger_hover_bd = "#7f3643" if dark else "rgba(207,55,70,0.38)"
        pause_bg = "#2b2316" if dark else "rgba(255,252,246,0.82)"
        pause_hover = "#392e1b" if dark else "rgba(251,238,214,0.92)"
        resume_bg = "#172533" if dark else "rgba(38,111,161,0.11)"
        resume_hover = "#1e3245" if dark else "rgba(38,111,161,0.18)"
        stop_bg = "#30191e" if dark else "rgba(255,248,248,0.84)"
        stop_hover = "#402028" if dark else "rgba(252,232,236,0.94)"
        msg_bg = p["surface"]

        self.setStyleSheet(f"""
QMainWindow, QDialog {{background:{p['bg']};}}
QMessageBox {{background:{msg_bg};}}
QMessageBox QLabel {{color:{p['text']};font-size:13px;}}
QMessageBox QPushButton {{min-width:72px;min-height:26px;padding:4px 12px;border-radius:8px;border:1px solid {glass_line_strong};background:{glass_ctrl};color:{p['text']};}}
QMessageBox QPushButton:hover {{background:{glass_ctrl_hover};border-color:{p['primary']};}}
QWidget {{color:{p['text']};font-family:'Microsoft YaHei UI';font-size:13px;}}
QLabel {{background:transparent;border:0;}}
QLabel[role='brand'] {{font-family:'Segoe UI Variable Display','Segoe UI';font-size:16px;font-weight:700;}}
QLabel[role='title'] {{font-size:20px;font-weight:700;}}
QLabel[role='eyebrow'] {{color:{p['muted']};font-size:12px;font-weight:600;}}
QLabel[role='section'] {{font-size:13px;font-weight:600;}}
QLabel[role='muted'] {{color:{p['muted']};font-size:12px;}}
QLabel[role='small'] {{color:{p['muted']};font-size:11px;}}
QLabel[role='clock'] {{font-family:'Bahnschrift','Segoe UI Variable Display','Cascadia Mono','Consolas';font-size:44px;font-weight:400;letter-spacing:0.5px;}}
QLabel[role='metric'] {{font-family:'Segoe UI Variable Display','Segoe UI';font-size:24px;font-weight:700;}}
QLabel[role='metricSmall'] {{font-family:'Segoe UI Variable Display','Segoe UI';font-size:19px;font-weight:600;}}
QLabel[role='badge'] {{border-radius:12px;padding:3px 10px;background:{pill_bg};border:1px solid {glass_line};font-size:11px;font-weight:600;color:{p['muted']};}}
QLabel[role='pill'] {{border-radius:10px;padding:2px 8px;background:{pill_bg};border:1px solid {glass_line};font-size:11px;color:{p['muted']};}}
QLabel[role='stepNum'] {{border-radius:11px;padding:0;background:{pill_bg};border:1px solid {glass_line};font-size:11px;font-weight:700;color:{p['primary']};}}
#divider {{background:{divider_bg};}}
#themeGroup {{background:transparent;border:0;}}
QPushButton {{border:1px solid {glass_line};border-radius:10px;padding:5px 10px;background:{glass_ctrl};color:{p['text']};}}
QPushButton:hover {{background:{glass_ctrl_hover};border-color:{glass_line_strong};}}
QPushButton:pressed {{background:{glass_disabled};}}
QPushButton:focus {{border:1px solid {p['accent']};}}
QPushButton[kind='quiet'] {{border:1px solid transparent;border-radius:10px;background:transparent;padding:4px 9px;color:{p['text_secondary'] if not dark else p['muted']};}}
QPushButton[kind='quiet']:hover {{background:{glass_ctrl};border-color:{glass_line};color:{p['text']};}}
QPushButton[kind='inline'] {{border:1px solid transparent;background:transparent;padding:1px 8px;border-radius:7px;color:{p['muted']};font-size:11px;}}
QPushButton[kind='inline']:hover {{background:{glass_ctrl};border-color:{glass_line};color:{p['text']};}}
QPushButton[kind='inline']:disabled {{color:{p['disabled']};background:transparent;border-color:transparent;}}
QPushButton[kind='outline'] {{border:1px solid {glass_line};border-radius:10px;background:{glass_ctrl};color:{p['text_secondary']};font-size:12px;}}
QPushButton[kind='outline']:hover {{background:{glass_ctrl_hover};border-color:{glass_line_strong};color:{p['text']};}}
QPushButton[kind='outline']:disabled {{color:{p['disabled']};background:{glass_disabled};border-color:{glass_line};}}
QPushButton[kind='dangerOutline'] {{border:1px solid {glass_line};border-radius:10px;background:{glass_ctrl};color:{p['text_secondary']};font-size:12px;}}
QPushButton[kind='dangerOutline']:hover {{background:{danger_hover_bg};border-color:{danger_hover_bd};color:{p['red']};}}
QPushButton[kind='dangerOutline']:disabled {{color:{p['disabled']};background:{glass_disabled};border-color:{glass_line};}}
QPushButton[kind='theme'] {{border:0;background:transparent;padding:2px 4px;color:{p['text_secondary'] if not dark else p['muted']};font-size:11px;border-radius:7px;}}
QPushButton[kind='theme']:hover {{background:transparent;color:{p['text']};}}
QPushButton[kind='theme']:checked {{background:transparent;color:{p['primary']};font-weight:600;}}
QPushButton[kind='action'] {{border-radius:12px;font-size:12px;font-weight:600;padding:6px 10px;}}
QPushButton[action='start'] {{background:{start_bg};border:1px solid {p['primary']};color:{p['on_primary']};font-weight:600;border-radius:12px;}}
QPushButton[action='start']:hover {{background:{start_hover};border-color:{p['primary_hover']};}}
QPushButton[action='pause'] {{background:{pause_bg};border:1px solid {p['amber']};color:{p['amber']};}}
QPushButton[action='pause']:hover {{background:{pause_hover};border-color:{p['amber']};}}
QPushButton[action='resume'] {{background:{resume_bg};border:1px solid {p['accent']};color:{p['accent']};}}
QPushButton[action='resume']:hover {{background:{resume_hover};border-color:{p['accent']};}}
QPushButton[action='stop'] {{background:{stop_bg};border:1px solid {p['red']};color:{p['red']};}}
QPushButton[action='stop']:hover {{background:{stop_hover};border-color:{p['red']};}}
QPushButton[kind='action']:disabled {{color:{p['disabled']};background:{glass_disabled};border:1px solid {glass_line};}}
QPushButton[action='start'][pending='true']:disabled {{color:{p['primary']};background:{p['primary_soft']};border:1px solid {p['primary']};}}
QPushButton[action='pause'][pending='true']:disabled {{color:{p['amber']};background:{p['amber_bg']};border:1px solid {p['amber']};}}
QPushButton[action='resume'][pending='true']:disabled {{color:{p['accent']};background:{p['accent_bg']};border:1px solid {p['accent']};}}
QPushButton[action='stop'][pending='true']:disabled {{color:{p['red']};background:{p['red_bg']};border:1px solid {p['red']};}}
QPushButton[kind='secondary'] {{background:{p['primary_soft']};color:{p['primary']};border:1px solid {glass_line};border-radius:10px;font-weight:600;font-size:12px;}}
QPushButton[kind='secondary']:hover {{border-color:{p['primary']};}}
QPushButton[kind='secondary']:disabled {{background:{glass_disabled};color:{p['disabled']};border-color:{glass_line};}}
QToolButton {{background:transparent;border:0;border-radius:7px;padding:3px;}}
QToolButton:hover {{background:{glass_ctrl};}}
QToolButton[kind='preview']:hover {{background:{glass_ctrl};}}
QCheckBox {{spacing:7px;font-size:12px;}}
QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox {{background:{glass_field};border:1px solid {glass_line};border-radius:9px;padding:4px 7px;min-height:18px;}}
QComboBox {{padding-right:24px;}}
QComboBox:hover, QLineEdit:hover {{border-color:{glass_line_strong};}}
QComboBox:focus, QLineEdit:focus {{border-color:{p['accent']};}}
QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{background:{glass_disabled};color:{p['disabled']};}}
QFrame[kind='numberField'] {{background:{glass_field};border:1px solid {glass_line};border-radius:9px;}}
QFrame[kind='numberField']:hover:!disabled {{border-color:{glass_line_strong};}}
QFrame[kind='numberField']:disabled {{background:{glass_disabled};color:{p['disabled']};}}
QFrame[kind='numberField'][focused='true'] {{border-color:{p['accent']};}}
QFrame[kind='numberField'] QSpinBox, QFrame[kind='numberField'] QDoubleSpinBox {{background:transparent;border:0;padding:0 5px;min-height:24px;}}
QFrame[kind='numberField'] QLineEdit {{background:transparent;border:0;padding:0 4px;min-height:24px;}}
QFrame[kind='numberField'] QSpinBox:disabled, QFrame[kind='numberField'] QDoubleSpinBox:disabled, QFrame[kind='numberField'] QLineEdit:disabled {{color:{p['disabled']};}}
QFrame[kind='numberField'] QSpinBox::up-button, QFrame[kind='numberField'] QSpinBox::down-button,
QFrame[kind='numberField'] QDoubleSpinBox::up-button, QFrame[kind='numberField'] QDoubleSpinBox::down-button {{width:0;height:0;border:0;}}
QToolButton[kind='stepper'] {{background:{glass_ctrl};border:1px solid {glass_line};border-radius:6px;color:{p['muted']};font-family:'Segoe UI';font-size:15px;}}
QToolButton[kind='stepper']:hover {{background:{glass_ctrl_hover};border-color:{glass_line_strong};color:{p['text']};}}
QToolButton[kind='stepper']:pressed {{background:{glass_disabled};color:{p['text']};}}
QToolButton[kind='stepper']:focus {{border-color:{p['accent']};}}
QToolButton[kind='stepper']:disabled {{color:{p['disabled']};background:{glass_disabled};}}
QToolButton[kind='reveal'] {{background:{glass_ctrl};border:1px solid {glass_line};border-radius:6px;color:{p['muted']};font-size:11px;padding:0 4px;}}
QToolButton[kind='reveal']:hover {{background:{glass_ctrl_hover};border-color:{glass_line_strong};color:{p['text']};}}
QToolButton[kind='reveal']:pressed, QToolButton[kind='reveal']:checked {{background:{glass_ctrl_hover};color:{p['text']};border-color:{glass_line_strong};}}
QToolButton[kind='reveal']:focus {{border-color:{p['accent']};}}
QComboBox::drop-down {{border:0;width:24px;background:transparent;}}
QComboBox::down-arrow {{image:none;width:0;height:0;}}
QComboBox QAbstractItemView {{background:{p['surface']};color:{p['text']};selection-background-color:{p['subtle']};border:1px solid {p['line_strong']};border-radius:0px;padding:3px;}}
QMenu {{background:{p['surface']};color:{p['text']};border:1px solid {p['line_strong']};border-radius:0px;padding:4px;}}
QMenu::item {{padding:6px 14px;border-radius:6px;font-size:12px;}}
QMenu::item:selected {{background:{p['subtle']};}}
QMenu::item:disabled {{color:{p['disabled']};}}
QMenu::separator {{height:1px;background:{p['line']};margin:4px 8px;}}
QProgressBar {{background:{divider_bg};border:0;border-radius:3px;}}
QProgressBar::chunk {{background:{p['accent']};border-radius:3px;}}
QListWidget#activityList, QListWidget#activityDialogList {{background:transparent;border:0;outline:0;}}
QScrollBar:vertical {{background:transparent;width:5px;margin:2px 0;}}
QScrollBar::handle:vertical {{background:{p['line_strong']};border-radius:2px;min-height:24px;}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height:0;}}
QToolTip {{background:{p['surface']};color:{p['text']};border:1px solid {p['line_strong']};padding:5px 9px;border-radius:0px;}}
""")
        self.brand_mark.update()
        self.qr_label.update()
        inactive_theme_color = p["muted"] if dark else "#4e453d"
        for name, b in self.theme_buttons.items():
            b.setChecked(name == theme)
            b.setIcon(icon("sun" if name == "light" else "moon", p["primary"] if name == theme else inactive_theme_color, 15))
        self.theme_bar.set_active_theme(theme, animate=bool(previous and previous is not PALETTES[theme]))
        self.settings_button.setIcon(icon("settings", p["muted"] if dark else p["text_secondary"], 15))
        self._update_copy_icon()
        for action, b in self.action_buttons.items():
            b.setIcon(icon(action, self._action_icon_color(action, b.isEnabled(), p), 15))
        preview_color = p["muted"] if dark else "#5a5047"
        for b in self.preview_buttons.values():
            b.setIcon(icon("resume", preview_color, 12))
        self.workspace.invalidate()
        for dlg in (self.settings_window, self.activity_window, self.help_window):
            if isinstance(dlg, GlassDialog):
                dlg.refresh_backdrop()
        self.activity_list.viewport().update()
        if self._activity_dialog_list is not None:
            self._activity_dialog_list.viewport().update()
        self._refresh_qr()
        self._tick()
        if snapshots:
            self._theme_overlays = [ThemeOverlay(target, snapshot) for target, snapshot in snapshots]
            for overlay in self._theme_overlays:
                overlay.show()
                overlay.raise_()
            animation = self._theme_animation = QVariantAnimation(self)
            animation.setDuration(240)
            animation.setStartValue(0.0)
            animation.setEndValue(1.0)
            animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
            animation.valueChanged.connect(lambda progress: self._theme_frame(progress, start_colors, p))
            animation.finished.connect(self._finish_theme_transition)
            self._theme_frame(0.0, start_colors, p)
            animation.start()
        else:
            self._sync_title_bars()

    def _theme_frame(self, progress, before, after):
        for overlay in self._theme_overlays:
            try:
                overlay.opacity = 1.0 - progress
                overlay.update()
            except RuntimeError:
                pass
        colors = {}
        for key in ("bg", "text"):
            old, new = QColor(before[key]), QColor(after[key])
            colors[key] = QColor(*(round(a + (b - a) * progress) for a, b in zip(old.getRgb()[:3], new.getRgb()[:3]))).name()
        self._sync_title_bars(colors)

    def _finish_theme_transition(self, settle=True):
        if self._theme_animation:
            self._theme_animation.stop()
            self._theme_animation.deleteLater()
            self._theme_animation = None
        for overlay in self._theme_overlays:
            try:
                overlay.hide()
                overlay.deleteLater()
            except RuntimeError:
                pass
        self._theme_overlays = []
        if settle and hasattr(self, "palette_values"):
            self._sync_title_bars()

    @staticmethod
    def _clear_window_title_cache(widget):
        if QApplication.platformName() == "windows" and widget is not None:
            try:
                if widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
                    clear_title_bar_cache(int(widget.winId()))
            except RuntimeError:
                pass

    def _sync_title_bars(self, colors=None, force=False):
        if self.closed:
            return
        self._title_colors = colors or self.palette_values
        if QApplication.platformName() == "windows":
            for window in (self, *self.findChildren(QDialog)):
                if window.isVisible():
                    set_title_bar_theme(
                        int(window.winId()),
                        self.config.theme == "dark",
                        self._title_colors["bg"],
                        self._title_colors["text"],
                        force=force,
                    )

    def mouseMoveEvent(self, event):
        if not self.closed and hasattr(self, "workspace"):
            self.workspace.set_pointer_pos(self.workspace.mapFrom(self, event.position().toPoint()))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if not self.closed and hasattr(self, "workspace"):
            self.workspace.set_pointer_pos(None)
        super().leaveEvent(event)

    def eventFilter(self, watched, event):
        etype = event.type()
        if etype == QEvent.Type.DevicePixelRatioChange:
            if watched is self:
                if hasattr(self, "workspace"):
                    self.workspace.invalidate()
                if hasattr(self, "brand_mark"):
                    self.brand_mark.update()
                self._refresh_qr()
            elif isinstance(watched, GlassDialog) and watched.parentWidget() is self:
                watched.refresh_backdrop()
                if isinstance(watched, ActivityDialog):
                    watched._reflow()
        elif etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove) and not self.closed and isinstance(watched, QWidget):
            try:
                top = watched.window()
                backdrop = None
                if top is self and hasattr(self, "workspace"):
                    backdrop = self.workspace
                elif isinstance(top, GlassDialog) and top.parentWidget() is self and top.isVisible():
                    backdrop = top.backdrop
                if backdrop is not None and backdrop.isVisible():
                    pos = watched.mapTo(backdrop, event.position().toPoint())
                    prev = self._last_pointer_points.get(backdrop)
                    if prev is None or abs(pos.x() - prev.x()) >= 2 or abs(pos.y() - prev.y()) >= 2:
                        self._last_pointer_points[backdrop] = pos
                        backdrop.set_pointer_pos(pos)
            except RuntimeError:
                pass
        elif isinstance(watched, (QMainWindow, QDialog)) and (watched is self or self.isAncestorOf(watched)):
            if etype in (QEvent.Type.Show, QEvent.Type.WindowActivate, QEvent.Type.WindowDeactivate):
                if etype == QEvent.Type.WindowDeactivate and not self.closed:
                    try:
                        backdrop = self.workspace if watched is self else getattr(watched, "backdrop", None)
                        if backdrop is not None:
                            self._last_pointer_points.pop(backdrop, None)
                            backdrop.set_pointer_pos(None)
                    except RuntimeError:
                        pass
                self._sync_title_bars(self._title_colors, force=True)
                QTimer.singleShot(0, self, lambda: self._sync_title_bars(self._title_colors, force=True))
            elif etype == QEvent.Type.Leave and not self.closed:
                try:
                    backdrop = self.workspace if watched is self else getattr(watched, "backdrop", None)
                    if backdrop is not None:
                        self._last_pointer_points.pop(backdrop, None)
                        backdrop.set_pointer_pos(None)
                except RuntimeError:
                    pass
            elif etype == QEvent.Type.Close:
                backdrop = getattr(watched, "backdrop", None)
                if backdrop is not None:
                    self._last_pointer_points.pop(backdrop, None)
                self._clear_window_title_cache(watched)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        self._finish_theme_transition()
        super().resizeEvent(event)

    def _on_event(self, kind, payload):
        self.events.put((kind, payload))

    def _make_activity_item(self, stamp, level, message):
        item = QListWidgetItem(f"{stamp}  {message}")
        item.setData(ActivityDelegate.ROLE_TIME, stamp)
        item.setData(ActivityDelegate.ROLE_LEVEL, level)
        item.setData(ActivityDelegate.ROLE_MESSAGE, message)
        item.setToolTip(f"{stamp}  {message}")
        return item

    def _sync_activity_chrome(self):
        count = len(self.activity_entries)
        self.activity_count_label.setText(f"{count} 条")
        self.activity_clear_button.setEnabled(count > 0)
        self.activity_list.setVisible(count > 0)
        self.activity_empty_label.setVisible(count == 0)
        if self._activity_dialog_count is not None:
            self._activity_dialog_count.setText(f"共 {count} 条记录")
        if self._activity_dialog_list is not None:
            self._activity_dialog_list.setVisible(count > 0)
        if self._activity_dialog_empty is not None:
            self._activity_dialog_empty.setVisible(count == 0)
        if self._activity_dialog_copy is not None:
            self._activity_dialog_copy.setEnabled(count > 0)
        if self._activity_dialog_clear is not None:
            self._activity_dialog_clear.setEnabled(count > 0)

    def _copy_selected_activity(self, list_widget):
        item = list_widget.currentItem()
        if item is not None:
            QApplication.clipboard().setText(item.text())

    def _copy_all_activity(self):
        if not self.activity_entries:
            return
        lines = [f"{stamp}  {msg}" for stamp, _, msg in self.activity_entries]
        QApplication.clipboard().setText("\n".join(lines))

    def _show_activity_menu(self, list_widget, pos, in_dialog=False):
        menu = QMenu(list_widget)
        item = list_widget.itemAt(pos)
        item_text = item.text() if item is not None else ""
        if item is not None:
            list_widget.setCurrentItem(item)
        copy_item = menu.addAction("复制此条记录")
        copy_item.setEnabled(item is not None)
        copy_item.triggered.connect(lambda: item_text and QApplication.clipboard().setText(item_text))
        copy_all = menu.addAction("复制全部记录")
        copy_all.setEnabled(bool(self.activity_entries))
        copy_all.triggered.connect(self._copy_all_activity)
        if not in_dialog:
            view_all = menu.addAction("查看全部")
            view_all.triggered.connect(self.open_activity_log)
        menu.addSeparator()
        clear_act = menu.addAction("清空记录")
        clear_act.setEnabled(bool(self.activity_entries))
        clear_act.triggered.connect(self.clear_activity_log)
        menu.exec(list_widget.viewport().mapToGlobal(pos))

    def _install_activity_copy_shortcut(self, list_widget):
        shortcut = QShortcut(QKeySequence.StandardKey.Copy, list_widget)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(lambda lw=list_widget: self._copy_selected_activity(lw))

    def _log(self, message, level="info"):
        if self.closed:
            return
        stamp = f"{datetime.now():%H:%M:%S}"
        entry = (stamp, level, str(message))
        main_sb = self.activity_list.verticalScrollBar()
        main_old_scroll = main_sb.value()
        main_at_top = main_old_scroll == 0
        dialog_list = self._activity_dialog_list
        dialog_was_hidden = False
        old_scroll = 0
        at_top = True
        if dialog_list is not None:
            try:
                dialog_was_hidden = dialog_list.isHidden()
                scrollbar = dialog_list.verticalScrollBar()
                old_scroll = scrollbar.value()
                at_top = old_scroll == 0
            except RuntimeError:
                dialog_list = None
        was_empty = len(self.activity_entries) == 0
        self.activity_entries.insert(0, entry)
        if len(self.activity_entries) > MAX_ACTIVITY_ENTRIES:
            self.activity_entries.pop()
            if self.activity_list.count() >= MAX_ACTIVITY_ENTRIES:
                self.activity_list.takeItem(self.activity_list.count() - 1)
            if dialog_list is not None:
                try:
                    if dialog_list.count() >= MAX_ACTIVITY_ENTRIES:
                        dialog_list.takeItem(dialog_list.count() - 1)
                except RuntimeError:
                    dialog_list = None
        self.activity_list.insertItem(0, self._make_activity_item(*entry))
        if dialog_list is not None:
            try:
                dialog_list.insertItem(0, self._make_activity_item(*entry))
            except RuntimeError:
                dialog_list = None
        # Ensure hidden lists become visible BEFORE reflowing wrapped multiline heights.
        self._sync_activity_chrome()
        if main_at_top or was_empty:
            self.activity_list.scrollToTop()
        else:
            main_row_height = max(1, self.activity_list.sizeHintForRow(0))
            main_sb.setValue(min(main_sb.maximum(), main_old_scroll + main_row_height))
        if dialog_list is not None:
            try:
                dialog_list.doItemsLayout()
                if at_top or dialog_was_hidden:
                    dialog_list.scrollToTop()
                    if dialog_was_hidden and self.activity_window is not None:
                        QTimer.singleShot(0, self.activity_window, self.activity_window._reflow)
                else:
                    row_height = max(0, dialog_list.sizeHintForRow(0))
                    scrollbar = dialog_list.verticalScrollBar()
                    scrollbar.setValue(min(scrollbar.maximum(), old_scroll + row_height))
            except RuntimeError:
                pass
        if self._activity_dialog_copy_timer is not None:
            try:
                self._activity_dialog_copy_timer.stop()
            except RuntimeError:
                pass
        if self._activity_dialog_copy is not None:
            try:
                if self._activity_dialog_copy.text() != "复制全部":
                    self._activity_dialog_copy.setText("复制全部")
            except RuntimeError:
                pass

    def clear_activity_log(self):
        self.activity_entries.clear()
        self.activity_list.clear()
        if self._activity_dialog_list is not None:
            try:
                self._activity_dialog_list.clear()
            except RuntimeError:
                pass
        if self._activity_dialog_copy_timer is not None:
            try:
                self._activity_dialog_copy_timer.stop()
            except RuntimeError:
                pass
        if self._activity_dialog_copy is not None:
            try:
                if self._activity_dialog_copy.text() != "复制全部":
                    self._activity_dialog_copy.setText("复制全部")
            except RuntimeError:
                pass
        self._sync_activity_chrome()

    def open_activity_log(self):
        if self.activity_window and self.activity_window.isVisible():
            if self.activity_window.isMinimized():
                self.activity_window.showNormal()
            self.activity_window.raise_()
            self.activity_window.activateWindow()
            return
        self.activity_window = dialog = ActivityDialog(self, lambda: self._activity_dialog_list)
        dialog.backdrop.set_ambient_state(mode=self._ambient_mode, phase=self._ambient_phase)
        dialog.setWindowTitle("活动记录")
        dialog.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        dialog.resize(528, 428)
        dialog.setMinimumSize(420, 300)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        def closed():
            self._finish_theme_transition()
            if self.activity_window is dialog:
                self._clear_window_title_cache(dialog)
                self.activity_window = None
                self._activity_dialog_list = None
                self._activity_dialog_count = None
                self._activity_dialog_empty = None
                self._activity_dialog_copy = None
                self._activity_dialog_copy_timer = None
                self._activity_dialog_clear = None

        dialog.finished.connect(closed)
        dialog.destroyed.connect(closed)
        layout = dialog.body_layout
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(text("活动记录", "title"))
        self._activity_dialog_count = text(f"共 {len(self.activity_entries)} 条记录", "small")
        title_box.addWidget(self._activity_dialog_count)
        top.addLayout(title_box)
        top.addStretch()

        copy_all = self._activity_dialog_copy = QPushButton("复制全部")
        copy_all.setProperty("kind", "outline")
        copy_all.setFixedHeight(30)
        copy_all.setAutoDefault(False)
        copy_all.setDefault(False)
        copy_all.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_timer = self._activity_dialog_copy_timer = QTimer(copy_all)
        copy_timer.setSingleShot(True)
        copy_timer.timeout.connect(lambda: copy_all.setText("复制全部"))

        def copy_entries():
            if not self.activity_entries:
                return
            self._copy_all_activity()
            copy_all.setText("已复制")
            copy_timer.start(1500)

        copy_all.clicked.connect(copy_entries)
        top.addWidget(copy_all)

        clear_btn = self._activity_dialog_clear = QPushButton("清空")
        clear_btn.setProperty("kind", "dangerOutline")
        clear_btn.setFixedHeight(30)
        clear_btn.setAutoDefault(False)
        clear_btn.setDefault(False)
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self.clear_activity_log)
        top.addWidget(clear_btn)
        layout.addLayout(top)

        list_card, card_layout = card((10, 10, 10, 10), 0, radius=18)
        full_list = self._activity_dialog_list = QListWidget()
        full_list.setObjectName("activityDialogList")
        full_list.setFrameShape(QFrame.Shape.NoFrame)
        full_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        full_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        full_list.setMouseTracking(True)
        full_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        full_list.setItemDelegate(ActivityDelegate(self, multiline=True, parent=full_list))
        for entry in self.activity_entries:
            full_list.addItem(self._make_activity_item(*entry))
        self._install_activity_copy_shortcut(full_list)
        full_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        full_list.customContextMenuRequested.connect(lambda pos: self._show_activity_menu(full_list, pos, in_dialog=True))
        full_list.viewport().installEventFilter(dialog)
        card_layout.addWidget(full_list, 1)

        empty_label = self._activity_dialog_empty = text("暂无活动记录", "muted")
        empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(empty_label, 1)
        layout.addWidget(list_card, 1)
        self._sync_activity_chrome()
        dialog.show()

    def _tick(self):
        if self.closed:
            return
        for _ in range(100):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "action":
                level = "amber" if payload == "pause" else "red" if payload == "stop" else "accent"
                self._log(LABELS[payload] + "成功", level=level)
                sound_state = self.controller.snapshot()
                if sound_state["sound_enabled"] and sound_state["sound_actions"].get(payload, True):
                    self._preview(payload, log=False)
            elif kind == "size_alert":
                self._log(f"录制达到 {format_size(payload)}，已触发本次大小提醒。", level="amber")
                self._preview("size_alert", log=False)
            elif kind == "error":
                self._log(str(payload), level="red")
            elif kind == "log":
                self._log(str(payload), level="accent")
            elif kind == "command_result":
                self._busy = False
                self._pending_action = None
                try:
                    payload.result()
                except OBSRequestError:
                    pass  # Already logged via controller error event.
                except Exception as exc:
                    self._log("操作未完成：" + str(exc), level="red")
        state = self.controller.snapshot()
        if not self._busy and not state["busy"] and self._pending_action is not None:
            self._pending_action = None
        p = self.palette_values
        dark = p is PALETTES["dark"]
        live = state["connected"] and not state["stale"]
        if live and self._reconnect_cooling:
            self._reconnect_timer.stop()
            self._reconnect_cooling = False
        connecting = not live and not state["connected"] and (
            self._reconnect_cooling or str(state["message"]).startswith("正在")
        )
        self._set_label_text(
            self.connection_label,
            "●  OBS 已连接" if live
            else "●  数据已过期" if state["connected"]
            else "●  正在连接" if connecting
            else "●  OBS 未连接",
        )
        badge_idle_bg = "#23201d" if dark else "rgba(120,104,88,0.11)"
        badge_idle_border = "#3a342f" if dark else "rgba(112,96,80,0.16)"
        badge_live_bg = "#172736" if dark else "rgba(38,111,161,0.12)"
        badge_live_border = "#2d5170" if dark else "rgba(38,111,161,0.30)"
        badge_stale_bg = "#2d2415" if dark else "rgba(196,120,24,0.13)"
        badge_stale_border = "#6c5328" if dark else "rgba(196,120,24,0.34)"
        badge_off_bg = "#30191e" if dark else "rgba(207,55,70,0.09)"
        badge_off_border = "#642b36" if dark else "rgba(207,55,70,0.28)"
        if live:
            conn_color, conn_bg, conn_bd = p["accent"], badge_live_bg, badge_live_border
        elif state["connected"]:
            conn_color, conn_bg, conn_bd = p["amber"], badge_stale_bg, badge_stale_border
        elif connecting:
            conn_color, conn_bg, conn_bd = p["muted"], badge_idle_bg, badge_idle_border
        else:
            conn_color, conn_bg, conn_bd = p["red"], badge_off_bg, badge_off_border
        self._set_cached_style(
            "connection",
            self.connection_label,
            f"color:{conn_color};"
            f"background:{conn_bg};"
            f"border:1px solid {conn_bd};"
            "padding:3px 10px;border-radius:12px;font-weight:600;",
        )
        mode = "amber" if (state["active"] and state["paused"] and live) else "red" if (state["active"] and live) else "accent" if live else None
        ambient_mode = "paused" if mode == "amber" else "live" if mode == "red" else "ready" if mode == "accent" else "offline"
        self._ambient_mode = ambient_mode
        self.workspace.set_ambient_state(mode=ambient_mode)
        for dlg in (self.settings_window, self.activity_window, self.help_window):
            if isinstance(dlg, GlassDialog) and dlg.isVisible():
                dlg.backdrop.set_ambient_state(mode=ambient_mode)
        state_bg_map = {
            "amber": "#2d2415" if dark else "rgba(196,120,24,0.13)",
            "red": "#341920" if dark else "rgba(207,55,70,0.12)",
            "accent": badge_live_bg,
        }
        state_bd_map = {
            "amber": "#6c5328" if dark else "rgba(196,120,24,0.34)",
            "red": "#752c3b" if dark else "rgba(207,55,70,0.34)",
            "accent": badge_live_border,
        }
        self._set_label_text(self.state_label, "●  " + state["state_text"])
        self._set_cached_style(
            "state",
            self.state_label,
            f"color:{p[mode] if mode else p['muted']};"
            f"background:{state_bg_map[mode] if mode else badge_idle_bg};"
            f"border:1px solid {state_bd_map[mode] if mode else badge_idle_border};"
            "padding:3px 10px;border-radius:12px;font-weight:600;",
        )
        self._set_label_text(self.clock_label, state["duration_text"])
        self._set_label_text(self.clock_caption, "上次录制时长" if not state["active"] and (state["bytes"] or state["duration_ms"]) else "录制时长")
        self._set_label_text(self.size_label, state["size_text"])
        self._set_label_text(
            self.threshold_label,
            f"提醒于 {_format_threshold_gb(state['threshold_gb'])} GB · 每次一次" if state["alert_enabled"] else "大小提醒已关闭",
        )
        self._set_label_text(
            self.size_exact_label,
            state["size_exact_text"] + (" · 上次数据" if state["stale"] and state["data_age_ms"] is not None else ""),
        )
        ratio = min(1000, int(state["bytes"] / max(1, state["threshold_bytes"]) * 1000)) if state["alert_enabled"] else 0
        if self.progress.value() != ratio:
            self.progress.setValue(ratio)
        chunk_color = p["disabled"] if not live else (p["red"] if state["alert_enabled"] and ratio >= 1000 else (p[mode] if mode else p["disabled"]))
        track_rgba = (255, 255, 255, 24) if dark else (104, 88, 72, 32)
        shine_rgba = (255, 255, 255, 58) if dark else (255, 255, 255, 130)
        self.progress.set_visual_colors(chunk_color, track_rgba, shine_rgba)
        self._set_cached_style(
            "progress",
            self.progress,
            f"QProgressBar{{background:{p['subtle']};border:0;border-radius:3px;}}"
            f"QProgressBar::chunk{{background:{chunk_color};border-radius:3px;}}",
        )
        self._set_label_text(
            self.limit_label,
            ("尚未收到 OBS 数据 · 等待连接 OBS" if state["data_age_ms"] is None else "数据已过期，等待重新连接 OBS")
            if state["stale"]
            else "本次录制已触发大小提醒" if (state["alert_enabled"] and state["alerted"])
            else "OBS 累计输出量 · 不依赖目录显示大小",
        )
        if self.sound_switch.isChecked() != state["sound_enabled"]:
            self.sound_switch.blockSignals(True)
            self.sound_switch.setChecked(state["sound_enabled"])
            self.sound_switch.blockSignals(False)
        if self.sound_muted_label.isVisible() == state["sound_enabled"]:
            self.sound_muted_label.setVisible(not state["sound_enabled"])
        for action, item in self.sound_vars.items():
            desired = state["sound_actions"].get(action, True)
            if item.isChecked() != desired:
                item.blockSignals(True)
                item.setChecked(desired)
                item.blockSignals(False)
            item.set_dimmed(not state["sound_enabled"])
        can_reconnect = not live and not self._busy and not state["busy"]
        if self.reconnect_button.isHidden() == can_reconnect:
            self.reconnect_button.setVisible(can_reconnect)
        reconnect_enabled = can_reconnect and not self._reconnect_cooling
        if self.reconnect_button.isEnabled() != reconnect_enabled:
            self.reconnect_button.setEnabled(reconnect_enabled)
        reconnect_text = "重连中…" if self._reconnect_cooling else "重连"
        if self.reconnect_button.text() != reconnect_text:
            self.reconnect_button.setText(reconnect_text)
        for action, b in self.action_buttons.items():
            enabled = state["allowed"][action] and not self._busy and not state["busy"]
            is_pending = "true" if (self._busy and self._pending_action == action) else "false"
            pending_changed = b.property("pending") != is_pending
            if pending_changed:
                b.setProperty("pending", is_pending)
                b.style().unpolish(b)
                b.style().polish(b)
            if b.isEnabled() != enabled or pending_changed:
                b.setEnabled(enabled)
                b.setIcon(icon(action, self._action_icon_color(action, enabled, p), 15))
        if self._busy and self._pending_action in LABELS:
            cmd_text = f"正在确认{LABELS[self._pending_action]}…"
        elif self._busy or state["busy"]:
            cmd_text = "正在等待 OBS 确认…"
        else:
            cmd_text = "OBS 确认后生效"
        self._set_label_text(self.command_label, cmd_text)
        if state["message"]:
            footer_text = state["message"]
        elif self._remote_error:
            footer_text = "●  已连接，手机遥控启动失败（请在设置中检查端口）"
        elif not self.remote:
            footer_text = "●  已连接，手机遥控未开启"
        elif self._known_addresses:
            footer_text = "●  已连接，手机与电脑状态同步"
        elif self._address_probed:
            footer_text = "●  已连接，未检测到可用局域网"
        else:
            footer_text = "●  已连接，正在发现局域网地址…"
        self._set_label_text(self.status_bar, footer_text)

    def _preview(self, action, log=True):
        try:
            if self.player is None and not self._player_injected:
                self.player = AudioPlayer()
            if self.player:
                self.player.play(action)
                if log:
                    self._log("试听：" + LABELS.get(action, "大小提醒"), level="info")
        except (OSError, RuntimeError) as exc:
            self._log("提示音播放失败：" + str(exc), level="red")

    def _clear_reconnect_cooldown(self):
        self._reconnect_cooling = False
        if not self.closed:
            self._tick()

    def reconnect_obs(self):
        if self.closed or self._busy or self._reconnect_cooling or self.controller.snapshot()["busy"]:
            return
        self._reconnect_cooling = True
        self.reconnect_button.setText("重连中…")
        self.reconnect_button.setEnabled(False)
        self._reconnect_timer.start(1200)
        self.controller.reconnect()
        self._log("正在手动重新连接 OBS…", level="info")
        self._tick()

    def perform(self, action):
        if self._busy or self.closed:
            return
        state = self.controller.snapshot()
        if state["busy"] or not state["allowed"].get(action):
            self._tick()
            return
        self._busy = True
        self._pending_action = action
        self.controller.submit(action).add_done_callback(lambda result: self.events.put(("command_result", result)))
        self._tick()

    def _toggle_sound(self, enabled):
        try:
            self.controller.set_sound_enabled(enabled)
        except OSError as exc:
            state = self.controller.snapshot()
            self.sound_switch.blockSignals(True)
            self.sound_switch.setChecked(state["sound_enabled"])
            self.sound_switch.blockSignals(False)
            self._log("提示音保存失败：" + str(exc), level="red")
        state = self.controller.snapshot()
        self.sound_muted_label.setVisible(not state["sound_enabled"])
        for item in self.sound_vars.values():
            item.set_dimmed(not state["sound_enabled"])

    def _save_sound_actions(self):
        try:
            self.controller.set_sound_actions({name: b.isChecked() for name, b in self.sound_vars.items()})
        except OSError as exc:
            state = self.controller.snapshot()
            for name, item in self.sound_vars.items():
                item.blockSignals(True)
                item.setChecked(state["sound_actions"][name])
                item.blockSignals(False)
            self._log("提示音保存失败：" + str(exc), level="red")

    def _start_remote(self):
        if self.remote:
            self.remote.stop()
            self.remote = None
        self._remote_error = ""
        error = "手机遥控已关闭"
        if self.config.remote_enabled:
            try:
                self.remote = self._create_remote(self.config.remote_port)
                remote = self.remote
                self._log(f"手机遥控已开启，网页端口 {remote.port}。", level="accent")
            except (OSError, ValueError) as exc:
                error = f"手机遥控启动失败：{exc}"
                self._remote_error = error
                self._log(error, level="red")
        self._sync_remote_ui(error)

    def _create_remote(self, port):
        if self.pairing_identity is None:
            self.pairing_identity = PairingIdentity.persistent()
        remote = RemoteServer(self.controller, port=port, identity=self.pairing_identity)
        try:
            remote.start()
        except OSError as exc:
            raise OSError(_format_remote_bind_error(port, exc)) from exc
        return remote

    def _request_address_refresh(self):
        if self.closed or not self.remote or self._address_probe_running:
            return
        self._address_probe_running = True

        def discover():
            try:
                addresses = lan_addresses()
            except Exception:
                addresses = []
            try:
                if not self.closed:
                    self.addresses_ready.emit(addresses)
            except RuntimeError:
                pass  # QApplication may already be shutting down.

        threading.Thread(target=discover, daemon=True, name="lan-discovery").start()

    def _select_network_address(self, index):
        if index < 0 or not self.remote or not self._known_addresses:
            return
        selected = self.address_combo.itemData(index)
        if selected is None:
            selected = self.address_combo.currentData()
        if not selected:
            return
        port = self.remote.port if self.remote else self.config.remote_port
        endpoint = (selected, port)
        # Single-adapter click without changing IP must not pin manual selection and block LAN failover.
        if len(self._known_addresses) <= 1 and self._last_remote_endpoint and selected == self._last_remote_endpoint[0]:
            return
        self._address_manually_selected = True
        if endpoint != self._last_remote_endpoint:
            self._last_remote_endpoint = endpoint
            self._reset_copy_link_feedback()

    def _on_addresses_ready(self, addresses):
        if self.closed:
            return
        self._address_probe_running = False
        first_probe = not self._address_probed
        self._address_probed = True
        if addresses != self._known_addresses or first_probe:
            self._known_addresses = list(addresses)
            if self.remote:
                self._sync_remote_ui(discover=False)

    def _sync_remote_ui(self, error="手机遥控已关闭", discover=True):
        if self.remote:
            self._remote_error = ""
        elif error != "手机遥控已关闭":
            self._remote_error = error
        selected = self.address_combo.currentData()
        port = self.remote.port if self.remote else self.config.remote_port
        previous_block = self.address_combo.blockSignals(True)
        try:
            self.address_combo.clear()
            if not self.remote:
                self.address_combo.addItem("手机遥控已关闭", None)
            elif self._known_addresses:
                for address in self._known_addresses:
                    self.address_combo.addItem(f"{address}:{port}", address)
            else:
                self.address_combo.addItem("未检测到局域网地址" if self._address_probed else "等待局域网地址…", None)
            if self.remote and self._address_manually_selected and selected in self._known_addresses:
                self.address_combo.setCurrentIndex(self.address_combo.findData(selected))
            elif selected not in self._known_addresses:
                self._address_manually_selected = False
        finally:
            self.address_combo.blockSignals(previous_block)
        self.address_combo.setEnabled(self.remote is not None and bool(self._known_addresses))
        if self.remote and self._known_addresses:
            self.mobile_status.setText("已开启")
            self._refresh_qr()
            self.qr_label.setToolTip("同一局域网下使用手机扫码即可连接")
        elif self.remote:
            self.mobile_status.setText("无局域网" if self._address_probed else "等待网络")
            self._qr_cache = (None, None)
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText("未检测到局域网\n请连接 Wi-Fi 或网线" if self._address_probed else "正在发现局域网\n请确认已连网")
            self.qr_label.setToolTip("请确认电脑已接入局域网；连网后会自动刷新二维码")
        else:
            self.mobile_status.setText("启动失败" if self._remote_error else "未开启")
            self._qr_cache = (None, None)
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText(error)
            self.qr_label.setToolTip(error)
        can_copy = self.remote is not None and bool(self._known_addresses)
        endpoint = (self.address_combo.currentData(), port) if can_copy else None
        if endpoint != self._last_remote_endpoint:
            self._last_remote_endpoint = endpoint
            self._reset_copy_link_feedback()
        elif not can_copy:
            self._reset_copy_link_feedback()
        self.copy_button.setEnabled(can_copy)
        self._update_copy_icon()
        self.open_button.setEnabled(self.remote is not None)
        if discover:
            self._request_address_refresh()

    def apply_settings(self, candidate):
        previous = self.controller.config
        obs_changed = any(
            getattr(candidate, key) != getattr(previous, key)
            for key in ("obs_host", "obs_port", "obs_password")
        )
        if obs_changed and self.controller.snapshot()["busy"]:
            raise ValueError("正在确认录制操作，请等待操作完成后再修改 OBS 连接")
        remote_changed = (candidate.remote_port, candidate.remote_enabled) != (previous.remote_port, previous.remote_enabled)
        replace_remote = candidate.remote_enabled and (remote_changed or self.remote is None)
        prepared = None
        remote_retry_error = None
        try:
            if replace_remote:
                if remote_changed:
                    prepared = self._create_remote(candidate.remote_port)
                else:
                    try:
                        prepared = self._create_remote(candidate.remote_port)
                    except (OSError, ValueError) as exc:
                        remote_retry_error = exc
            self.controller.apply_connection_config(candidate)
        except Exception:
            if prepared:
                prepared.stop()
            raise
        self.config = candidate
        if remote_changed or prepared is not None:
            old, self.remote = self.remote, prepared
            if old:
                old.stop()
            self._remote_error = ""
            self._sync_remote_ui()
            if self.remote:
                self._log(f"手机遥控已开启，网页端口 {self.remote.port}。", level="accent")
            elif remote_changed and not candidate.remote_enabled:
                self._log("手机遥控已关闭。", level="info")
        elif remote_retry_error is not None:
            error = f"手机遥控启动失败：{remote_retry_error}"
            self._remote_error = error
            self._log(error, level="red")
            self._sync_remote_ui(error)
        self._tick()
        return previous

    def _refresh_qr(self, *args):
        if not self.remote or not self.address_combo.currentData():
            return
        p = getattr(self, "palette_values", PALETTES["light"])
        target_url = self.remote.url(self.address_combo.currentData())
        dpr = max(2, int(math.ceil(self.devicePixelRatioF())))
        cache_key = (target_url, p["qr_fg"], p["qr_bg"], dpr)
        if self._qr_cache[0] == cache_key and self._qr_cache[1] is not None:
            self.qr_label.setPixmap(self._qr_cache[1])
            return
        code = qrcode.QRCode(box_size=1, border=2)
        code.add_data(target_url)
        code.make(fit=True)
        matrix = code.get_matrix()
        modules = len(matrix)
        canvas_px = 104 * dpr
        cell = max(1, canvas_px // modules)
        offset = (canvas_px - cell * modules) // 2
        pixmap = QPixmap(canvas_px, canvas_px)
        pixmap.fill(QColor(p["qr_bg"]))
        painter = QPainter(pixmap)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p["qr_fg"]))
        for row_index, row in enumerate(matrix):
            y = offset + row_index * cell
            for col_index, dark in enumerate(row):
                if dark:
                    painter.drawRect(offset + col_index * cell, y, cell, cell)
        painter.end()
        pixmap.setDevicePixelRatio(dpr)
        self._qr_cache = (cache_key, pixmap)
        self.qr_label.setPixmap(pixmap)

    def _reset_copy_link_feedback(self):
        self._copy_link_timer.stop()
        self._copy_confirmed = False
        if self.copy_button.text() != "复制链接":
            self.copy_button.setText("复制链接")
        self._update_copy_icon()

    def copy_link(self):
        if self.remote and self.address_combo.currentData():
            QApplication.clipboard().setText(self.remote.url(self.address_combo.currentData()))
            self._log("手机控制链接已复制，发送到自己的手机即可打开。", level="info")
            self._copy_confirmed = True
            self.copy_button.setText("已复制")
            self._update_copy_icon()
            self._copy_link_timer.start(1500)

    def open_remote(self):
        if not self.remote:
            return
        try:
            opened = webbrowser.open(self.remote.url("127.0.0.1"))
        except (OSError, webbrowser.Error) as exc:
            self._log(f"无法打开浏览器预览：{exc}", level="red")
            return
        if opened is False:
            self._log("未能自动打开系统浏览器，请手动复制链接打开。", level="amber")

    def reset_phone_pairing(self):
        parent = self.settings_window if (self.settings_window and self.settings_window.isVisible()) else self
        answer = QMessageBox.question(
            parent,
            "重置手机配对",
            "重置后，所有旧链接和已配对手机将失效，需要使用新链接重新连接。录制会继续。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            if self.remote:
                self.remote.reset_pairing()
            else:
                if self.pairing_identity is None:
                    self.pairing_identity = PairingIdentity.persistent()
                self.pairing_identity.rotate()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(parent, "配对未重置", str(exc))
            return
        if self.remote:
            self._refresh_qr()
        self._reset_copy_link_feedback()
        self._log("手机配对已重置，旧链接失效；请使用新链接或二维码连接。", level="amber")

    def open_settings(self):
        if self.settings_window and self.settings_window.isVisible():
            if self.settings_window.isMinimized():
                self.settings_window.showNormal()
            self.settings_window.raise_()
            self.settings_window.activateWindow()
            return
        dialog = self.settings_window = GlassDialog(self)
        dialog.backdrop.set_ambient_state(mode=self._ambient_mode, phase=self._ambient_phase)
        dialog.setWindowTitle("连接与提醒设置")
        dialog.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        dialog_height = 562
        if available is not None and available.height() > 0:
            dialog_height = min(562, max(420, available.height() - 48))
        dialog.setFixedSize(476, dialog_height)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        def closed():
            self._finish_theme_transition()
            if self.settings_window is dialog:
                self._clear_window_title_cache(dialog)
                self.settings_window = None

        dialog.finished.connect(closed)
        dialog.destroyed.connect(closed)
        layout = dialog.body_layout
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)

        head = QVBoxLayout()
        head.setContentsMargins(8, 0, 8, 0)
        head.setSpacing(2)
        head.addWidget(text("连接与提醒", "title"))
        hint = text("在 OBS「工具 → WebSocket 服务器设置」中启用服务器。", "muted")
        hint.setWordWrap(True)
        head.addWidget(hint)
        layout.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;border:0;}")
        scroll_content = QWidget()
        scroll_content.setStyleSheet("background:transparent;")
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setContentsMargins(8, 6, 8, 10)
        scroll_layout.setSpacing(12)

        obs_card, obs_layout = card((15, 11, 15, 11), 8, radius=18)
        obs_layout.addWidget(text("OBS WebSocket 连接", "section"))
        obs_form = QFormLayout()
        obs_form.setVerticalSpacing(8)
        obs_form.setHorizontalSpacing(14)
        obs_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        host = QLineEdit(self.config.obs_host)
        port = ValidatedSpinBox()
        port.setRange(1, 65535)
        port.setValue(self.config.obs_port)
        password = QLineEdit(self.config.obs_password)
        password.setEchoMode(QLineEdit.EchoMode.Password)
        password.setPlaceholderText("与 OBS WebSocket 密码保持一致")
        for title, widget in (("OBS 地址", host), ("OBS 端口", port), ("OBS 密码", password)):
            if isinstance(widget, QAbstractSpinBox):
                field = NumberField(widget, title)
            elif widget is password:
                field = PasswordField(widget, title)
            else:
                field = widget
            field.setFixedHeight(34)
            lbl = QLabel(title)
            lbl.setFixedWidth(88)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            obs_form.addRow(lbl, field)
        obs_layout.addLayout(obs_form)
        scroll_layout.addWidget(obs_card)

        remote_card, remote_layout = card((15, 11, 15, 11), 8, radius=18)
        remote_layout.addWidget(text("手机遥控与大小提醒", "section"))
        remote_form = QFormLayout()
        remote_form.setVerticalSpacing(8)
        remote_form.setHorizontalSpacing(14)
        remote_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        remote_port = ValidatedSpinBox()
        remote_port.setRange(1, 65535)
        remote_port.setValue(self.config.remote_port)
        threshold = ValidatedDoubleSpinBox()
        threshold.setRange(0.1, 102400)
        threshold.setDecimals(1)
        threshold.setSuffix(" GB")
        threshold.setValue(self.config.threshold_gb)
        remote_fields = {}
        for title, widget in (("手机网页端口", remote_port), ("大小提醒阈值", threshold)):
            field = NumberField(widget, title)
            field.setFixedHeight(34)
            lbl = QLabel(title)
            lbl.setFixedWidth(88)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            remote_form.addRow(lbl, field)
            remote_fields[title] = field
        remote_layout.addLayout(remote_form)
        remote_enabled = ChoiceCheck("开启手机局域网遥控")
        remote_enabled.setMinimumHeight(22)
        remote_enabled.setChecked(self.config.remote_enabled)
        alert_enabled = ChoiceCheck("达到大小阈值后提醒一次")
        alert_enabled.setMinimumHeight(22)
        alert_enabled.setChecked(self.config.alert_enabled)
        remote_port_field = remote_fields["手机网页端口"]
        threshold_field = remote_fields["大小提醒阈值"]
        remote_port_field.setEnabled(remote_enabled.isChecked())
        threshold_field.setEnabled(alert_enabled.isChecked())
        remote_enabled.toggled.connect(remote_port_field.setEnabled)
        alert_enabled.toggled.connect(threshold_field.setEnabled)
        remote_layout.addWidget(remote_enabled)
        remote_layout.addWidget(alert_enabled)
        scroll_layout.addWidget(remote_card)
        scroll_layout.addStretch()
        scroll.setWidget(scroll_content)
        def _refresh_scroll_glass():
            dialog.backdrop.update()
            obs_card.update()
            remote_card.update()
        scroll.verticalScrollBar().valueChanged.connect(_refresh_scroll_glass)
        layout.addWidget(scroll, 1)

        footer_actions = QVBoxLayout()
        footer_actions.setContentsMargins(8, 0, 8, 0)
        footer_actions.setSpacing(10)
        reset_pairing = QPushButton("重置所有手机配对")
        reset_pairing.setProperty("kind", "dangerOutline")
        reset_pairing.setFixedHeight(33)
        reset_pairing.setAutoDefault(False)
        reset_pairing.setDefault(False)
        reset_pairing.setCursor(Qt.CursorShape.PointingHandCursor)
        reset_pairing.clicked.connect(self.reset_phone_pairing)
        reset_pairing.setToolTip("更换配对凭证，所有旧链接和已配对浏览器立即失效")
        footer_actions.addWidget(reset_pairing)

        save_button = QPushButton("保存并应用")
        save_button.setProperty("action", "start")
        save_button.setFixedHeight(40)
        save_button.setAutoDefault(True)
        save_button.setDefault(True)
        save_button.setCursor(Qt.CursorShape.PointingHandCursor)
        footer_actions.addWidget(save_button)
        layout.addLayout(footer_actions)

        def apply():
            error_widget = None
            try:
                for spin in (port, remote_port):
                    if spin is remote_port and not remote_enabled.isChecked():
                        continue
                    cleaned_port = spin.lineEdit().text().strip(_INVISIBLE_EDGE_CHARS)
                    if cleaned_port.isascii() and cleaned_port.isdigit():
                        spin.lineEdit().setText(cleaned_port)
                if alert_enabled.isChecked():
                    raw_threshold = threshold.lineEdit().text().replace("\u3000", " ").strip(_INVISIBLE_EDGE_CHARS)
                    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:\s*[Gg][Bb])?", raw_threshold)
                    if match:
                        threshold.lineEdit().setText(f"{match.group(1)} GB")
                if not port.hasAcceptableInput():
                    error_widget = port
                    raise ValueError("OBS 端口请填写 1–65535 之间的整数")
                if remote_enabled.isChecked() and not remote_port.hasAcceptableInput():
                    error_widget = remote_port
                    raise ValueError("手机网页端口请填写 1–65535 之间的整数")
                if alert_enabled.isChecked() and not threshold.hasAcceptableInput():
                    error_widget = threshold
                    raise ValueError("大小提醒阈值请填写 0.1–102400 之间的数字（最多 1 位小数）")
                port.interpretText()
                if remote_enabled.isChecked():
                    remote_port.interpretText()
                    effective_remote_port = remote_port.value()
                else:
                    effective_remote_port = self.config.remote_port
                if alert_enabled.isChecked():
                    threshold.interpretText()
                    effective_threshold = round(threshold.value(), 1)
                else:
                    effective_threshold = self.config.threshold_gb
                try:
                    address = _validate_obs_host(host.text())
                except ValueError:
                    error_widget = host
                    raise
                if port.value() == effective_remote_port and remote_enabled.isChecked() and is_local_obs_host(address):
                    error_widget = remote_port
                    raise ValueError("手机端口不能与本机 OBS WebSocket 端口相同")
                candidate = AppConfig(
                    obs_host=address,
                    obs_port=port.value(),
                    obs_password=password.text(),
                    remote_port=effective_remote_port,
                    remote_enabled=remote_enabled.isChecked(),
                    threshold_gb=effective_threshold,
                    alert_enabled=alert_enabled.isChecked(),
                    sound_enabled=self.config.sound_enabled,
                    sound_actions=self.config.sound_actions.copy(),
                    theme=self.config.theme,
                    help_seen=self.config.help_seen,
                )
                previous = self.apply_settings(candidate)
            except (ValueError, OSError) as exc:
                if error_widget is None:
                    message = str(exc)
                    if remote_enabled.isChecked() and ("手机网页端口" in message or "无法监听端口" in message):
                        error_widget = remote_port
                    elif "凭据过长" in message:
                        error_widget = password
                QMessageBox.warning(dialog, "设置未保存", str(exc))
                if error_widget is not None:
                    error_widget.setFocus()
                    error_widget.selectAll()
                return
            connection_changed = any(
                getattr(candidate, key) != getattr(previous, key)
                for key in ("obs_host", "obs_port", "obs_password")
            )
            self._log("设置已保存" + ("，正在重新连接 OBS。" if connection_changed else "。"), level="accent")
            dialog.accept()

        save_button.clicked.connect(apply)
        dialog.show()

    def show_first_run_help(self):
        if self.closed or not self.isVisible() or self.config.help_seen:
            return
        self.show_help()
        try:
            self.controller.mark_help_seen()
        except OSError as exc:
            self._log(f"使用说明展示状态未保存，下次启动会再次显示：{exc}", level="amber")

    def show_help(self):
        if self.help_window:
            self.help_window.backdrop.set_ambient_state(mode=self._ambient_mode, phase=self._ambient_phase)
            self.help_window.refresh_backdrop()
            if not self.help_window.isVisible():
                self.help_window.show()
            elif self.help_window.isMinimized():
                self.help_window.showNormal()
            self.help_window.raise_()
            self.help_window.activateWindow()
            return
        dialog = self.help_window = GlassDialog(self)
        dialog.backdrop.set_ambient_state(mode=self._ambient_mode, phase=self._ambient_phase)
        dialog.setWindowTitle("使用说明")
        dialog.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setModal(False)
        dialog.setFixedWidth(448)
        layout = dialog.body_layout
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        head = QVBoxLayout()
        head.setContentsMargins(4, 0, 4, 0)
        head.setSpacing(2)
        head.addWidget(text("使用说明", "title"))
        head.addWidget(text("五步完成电脑监看与手机局域网遥控", "muted"))
        layout.addLayout(head)

        guide_card, guide_layout = card((16, 14, 16, 14), 10, radius=18)
        steps = (
            ("1", "打开 OBS，启用「工具 → WebSocket 服务器设置」。"),
            ("2", "在本软件「设置」中填写相同的端口和密码。"),
            ("3", "使用桌面或手机控制录制。声音由电脑播放，可分别关闭。"),
            ("4", "手机与电脑连接同一局域网后扫码；多网卡时可切换 IP。被防火墙拦截时，请允许本软件通过专用网络。"),
            ("5", "暂停需要 OBS 使用支持暂停的录制编码器。"),
        )
        for num, desc in steps:
            row = QHBoxLayout()
            row.setSpacing(10)
            badge = QLabel(num)
            badge.setProperty("role", "stepNum")
            badge.setFixedSize(22, 22)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
            body = text(desc, "body")
            body.setWordWrap(True)
            row.addWidget(body, 1)
            guide_layout.addLayout(row)

        tip_divider = QFrame()
        tip_divider.setObjectName("divider")
        tip_divider.setFixedHeight(1)
        guide_layout.addWidget(tip_divider)
        tip = text("关闭本软件会停止手机网页，不会结束 OBS 的录制。", "muted")
        tip.setWordWrap(True)
        guide_layout.addWidget(tip)
        layout.addWidget(guide_card)

        ok_button = QPushButton("知道了")
        ok_button.setProperty("action", "start")
        ok_button.setFixedHeight(38)
        ok_button.setAutoDefault(True)
        ok_button.setDefault(True)
        ok_button.setCursor(Qt.CursorShape.PointingHandCursor)
        ok_button.clicked.connect(dialog.accept)
        layout.addWidget(ok_button)
        dialog.finished.connect(lambda *_: self._finish_theme_transition())
        dialog.adjustSize()
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        target_height = dialog.sizeHint().height()
        if available is not None and available.height() > 0:
            target_height = min(target_height, max(320, available.height() - 48))
        dialog.setFixedSize(448, target_height)
        dialog.show()

    def closeEvent(self, event):
        if not self.closed:
            QApplication.instance().removeEventFilter(self)
            self._finish_theme_transition()
            self.closed = True
            self.timer.stop()
            self.network_timer.stop()
            self._copy_link_timer.stop()
            self._reconnect_timer.stop()
            self._ambient_timer.stop()
            if hasattr(self, "theme_bar"):
                self.theme_bar.stop_animation()
            if hasattr(self, "sound_switch"):
                self.sound_switch.stop_animation()
            self._last_pointer_points.clear()
            for dialog in self.findChildren(QDialog):
                self._clear_window_title_cache(dialog)
                dialog.close()
            self._clear_window_title_cache(self)
            if self.remote:
                self.remote.stop()
            self.controller.stop()
            if self.player:
                self.player.stop()
        event.accept()


def main():
    if sys.platform != "win32":
        raise SystemExit("OBS Monitor 桌面版仅支持 Windows")
    application = QApplication(sys.argv)
    application.setApplicationName("OBS Monitor")
    application.setFont(QFont("Microsoft YaHei UI", 10))
    application.setStyle("Fusion")
    instance = SingleInstance(parent=application)
    if not instance.claim():
        return
    window = MonitorApp()

    def activate():
        if window.closed:
            return
        if window.isMinimized():
            window.showNormal()
        window.show()
        window.raise_()
        window.activateWindow()
        for dialog in window.findChildren(QDialog):
            if dialog.isVisible():
                if dialog.isMinimized():
                    dialog.showNormal()
                dialog.raise_()
                dialog.activateWindow()

    instance.activate.connect(activate)
    application.aboutToQuit.connect(instance.close)
    window.show()
    sys.exit(application.exec())
