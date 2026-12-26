"""Theme palettes, offscreen liquid-glass rendering, vector icons, and QSS builder."""
from __future__ import annotations

from functools import lru_cache
import math
import random

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QIcon, QIconEngine, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QRadialGradient,
)
from PySide6.QtWidgets import QApplication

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
        bg="#0c0d10",
        bg_deep="#07080a",
        surface="#191b22",
        surface_alt="#111318",
        subtle="#242730",
        line="#2c303b",
        line_strong="#404656",
        text="#f4f5f8",
        text_secondary="#cdd2dc",
        muted="#8b92a1",
        primary="#f06a43",
        primary_hover="#f77d59",
        on_primary="#ffffff",
        primary_soft="#2d1c18",
        accent="#68b8f8",
        soft="#142536",
        accent_bg="#142536",
        red="#ff647c",
        red_bg="#321720",
        amber="#f6be58",
        amber_bg="#2f2412",
        disabled="#575e6d",
        disabled_icon="#666d7e",
        qr_bg="#f7f8fa",
        qr_fg="#111318",
        glass_fill=(24, 26, 33, 218),
        glass_fill_low=(20, 22, 28, 206),
        glass_rim_top=(255, 255, 255, 42),
        glass_rim_mid=(220, 228, 244, 18),
        glass_rim_bottom=(255, 255, 255, 11),
        glass_sheen_top=(255, 255, 255, 14),
        glass_sheen_bottom=(200, 214, 240, 4),
        glass_spot=(236, 242, 255, 20),
        shadow_far=(0, 0, 0, 152),
        shadow_near=(0, 0, 0, 112),
        inset_fill=(13, 15, 20, 216),
        inset_shadow=(0, 0, 0, 128),
        inset_border=(220, 228, 244, 22),
        inset_highlight=(255, 255, 255, 10),
        orb_a=(228, 100, 62, 18),
        orb_b=(68, 134, 214, 26),
        orb_c=(88, 96, 138, 18),
        orb_d=(138, 78, 86, 14),
        orb_live=(255, 86, 114, 34),
        orb_paused=(246, 188, 82, 30),
        orb_ready=(96, 176, 244, 32),
        noise_alpha=3,
    ),
}

_ICON_CACHE = {}
_NOISE_CACHE = {}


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
        current = current.scaled(
            tw, th, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
    out = current.scaled(
        max(24, w // 2), max(24, h // 2),
        Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
    )
    out.setDevicePixelRatio(1.0)
    return out


def _paint_ambient_orbs(painter, width, height, p, phase=0.0, state_mode=None):
    """Paint smooth base gradient and drifting radial ambient orbs anchored cleanly near bg."""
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
        sgrad = QRadialGradient(
            QPointF(width * 0.36 + drift_x * 0.5, height * 0.16),
            max(width, height) * 0.46,
        )
        sc0 = _rgba(state_rgba)
        sgrad.setColorAt(0.0, sc0)
        sgrad.setColorAt(0.55, QColor(sc0.red(), sc0.green(), sc0.blue(), int(sc0.alpha() * 0.32)))
        sgrad.setColorAt(1.0, QColor(sc0.red(), sc0.green(), sc0.blue(), 0))
        painter.fillRect(0, 0, width, height, sgrad)


def _paint_ambient_backdrop(painter, width, height, p, phase=0.0, state_mode=None):
    """Render warm liquid-glass ambient backdrop anchored cleanly near PALETTES[theme]['bg'] at (0,0)."""
    _paint_ambient_orbs(painter, width, height, p, phase, state_mode)
    tile = _noise_tile(p["noise_alpha"])
    painter.drawTiledPixmap(0, 0, width, height, tile if isinstance(tile, QPixmap) else QPixmap.fromImage(tile))


def render_ambient_backdrops(width, height, p, phase=0.0, state_mode=None):
    """Render ambient orbs at 1/4 resolution for ~16x fewer shaded pixels, then upscale + add 1:1 grain."""
    w = max(1, int(width))
    h = max(1, int(height))
    sw = max(32, w // 4)
    sh = max(32, h // 4)
    small = QPixmap(sw, sh)
    small.fill(QColor(p["bg"]))
    sp = QPainter(small)
    sp.setRenderHint(QPainter.RenderHint.Antialiasing)
    _paint_ambient_orbs(sp, sw, sh, p, phase, state_mode)
    sp.end()

    raw = small.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    rp = QPainter(raw)
    tile = _noise_tile(p["noise_alpha"])
    rp.drawTiledPixmap(0, 0, w, h, tile if isinstance(tile, QPixmap) else QPixmap.fromImage(tile))
    rp.end()
    raw.setDevicePixelRatio(1.0)

    mid = small.scaled(
        max(12, w // 10), max(12, h // 10),
        Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
    )
    blurred = mid.scaled(
        max(24, w // 2), max(24, h // 2),
        Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
    )
    blurred.setDevicePixelRatio(1.0)
    return raw, blurred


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


@lru_cache(maxsize=4)
def build_stylesheet(theme):
    """Build and cache the full desktop stylesheet for the requested theme."""
    p = PALETTES[theme]
    dark = theme == "dark"
    # Obsidian Studio dark palette: clean graphite elevation hierarchy with crisp specular edges.
    glass_ctrl = "#22252e" if dark else "rgba(255,254,251,0.82)"
    glass_ctrl_hover = "#2c303c" if dark else "rgba(255,254,251,0.96)"
    glass_field = "#111318" if dark else "rgba(255,253,249,0.78)"
    glass_disabled = "#16181f" if dark else "rgba(120,104,88,0.08)"
    glass_line = "#2f3441" if dark else "rgba(112,96,80,0.18)"
    glass_line_strong = "#474e61" if dark else "rgba(112,96,80,0.32)"
    pill_bg = "#1e2129" if dark else "rgba(255,253,249,0.78)"
    divider_bg = "rgba(220,228,244,0.08)" if dark else "rgba(112,96,80,0.14)"
    start_bg = (
        "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #e8623a,stop:1 #c84520)"
        if dark
        else "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #f0764d,stop:1 #dc5530)"
    )
    start_hover = (
        "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #f2724b,stop:1 #d64f29)"
        if dark
        else "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #e56a41,stop:1 #cb4a26)"
    )
    start_border = "#f4835e" if dark else p["primary"]
    danger_hover_bg = "#361822" if dark else "rgba(207,55,70,0.08)"
    danger_hover_bd = "#a13a4e" if dark else "rgba(207,55,70,0.38)"
    pause_bg = "#241d12" if dark else "rgba(255,252,246,0.82)"
    pause_hover = "#332817" if dark else "rgba(251,238,214,0.92)"
    pause_border = "#c99535" if dark else p["amber"]
    resume_bg = "#132232" if dark else "rgba(38,111,161,0.11)"
    resume_hover = "#1a3047" if dark else "rgba(38,111,161,0.18)"
    resume_border = "#4a92cf" if dark else p["accent"]
    stop_bg = "#2b151d" if dark else "rgba(255,248,248,0.84)"
    stop_hover = "#3c1c27" if dark else "rgba(252,232,236,0.94)"
    stop_border = "#d94d66" if dark else p["red"]
    secondary_bg = "#282226" if dark else p["primary_soft"]
    secondary_hover = "#362a2e" if dark else "#f9dfd5"
    secondary_border = "#9a4b38" if dark else glass_line
    secondary_text = "#ff906e" if dark else p["primary"]
    theme_checked_color = "#f4f5f8" if dark else p["primary"]
    action_disabled_border = "#242833" if dark else glass_line
    msg_bg = p["surface"]

    return f"""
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
QPushButton[kind='quiet']:focus {{border-color:{p['accent']};}}
QPushButton[kind='inline'] {{border:1px solid transparent;background:transparent;padding:1px 8px;border-radius:7px;color:{p['muted']};font-size:11px;}}
QPushButton[kind='inline']:hover {{background:{glass_ctrl};border-color:{glass_line};color:{p['text']};}}
QPushButton[kind='inline']:focus {{border-color:{p['accent']};}}
QPushButton[kind='inline']:disabled {{color:{p['disabled']};background:transparent;border-color:transparent;}}
QPushButton[kind='outline'] {{border:1px solid {glass_line};border-radius:10px;background:{glass_ctrl};color:{p['text_secondary']};font-size:12px;}}
QPushButton[kind='outline']:hover {{background:{glass_ctrl_hover};border-color:{glass_line_strong};color:{p['text']};}}
QPushButton[kind='outline']:focus {{border-color:{p['accent']};}}
QPushButton[kind='outline']:disabled {{color:{p['disabled']};background:{glass_disabled};border-color:{glass_line};}}
QPushButton[kind='dangerOutline'] {{border:1px solid {glass_line};border-radius:10px;background:{glass_ctrl};color:{p['text_secondary']};font-size:12px;}}
QPushButton[kind='dangerOutline']:hover {{background:{danger_hover_bg};border-color:{danger_hover_bd};color:{p['red']};}}
QPushButton[kind='dangerOutline']:focus {{border-color:{p['accent']};}}
QPushButton[kind='dangerOutline']:disabled {{color:{p['disabled']};background:{glass_disabled};border-color:{glass_line};}}
QPushButton[kind='theme'] {{border:1px solid transparent;background:transparent;padding:2px 4px;color:{p['text_secondary'] if not dark else p['muted']};font-size:11px;border-radius:7px;}}
QPushButton[kind='theme']:hover {{background:transparent;color:{p['text']};}}
QPushButton[kind='theme']:focus {{border-color:{p['accent']};}}
QPushButton[kind='theme']:checked {{background:transparent;color:{theme_checked_color};font-weight:600;}}
QPushButton[kind='action'] {{border-radius:12px;font-size:12px;font-weight:600;padding:6px 10px;}}
QPushButton[action='start'] {{background:{start_bg};border:1px solid {start_border};color:{p['on_primary']};font-weight:600;border-radius:12px;}}
QPushButton[action='start']:hover {{background:{start_hover};border-color:{p['primary_hover']};}}
QPushButton[action='pause'] {{background:{pause_bg};border:1px solid {pause_border};color:{p['amber']};}}
QPushButton[action='pause']:hover {{background:{pause_hover};border-color:{p['amber']};}}
QPushButton[action='resume'] {{background:{resume_bg};border:1px solid {resume_border};color:{p['accent']};}}
QPushButton[action='resume']:hover {{background:{resume_hover};border-color:{p['accent']};}}
QPushButton[action='stop'] {{background:{stop_bg};border:1px solid {stop_border};color:{p['red']};}}
QPushButton[action='stop']:hover {{background:{stop_hover};border-color:{p['red']};}}
QPushButton[kind='action']:disabled {{color:{p['disabled']};background:{glass_disabled};border:1px solid {action_disabled_border};}}
QPushButton[action='start'][pending='true']:disabled {{color:{p['primary']};background:{p['primary_soft']};border:1px solid {p['primary']};}}
QPushButton[action='pause'][pending='true']:disabled {{color:{p['amber']};background:{p['amber_bg']};border:1px solid {p['amber']};}}
QPushButton[action='resume'][pending='true']:disabled {{color:{p['accent']};background:{p['accent_bg']};border:1px solid {p['accent']};}}
QPushButton[action='stop'][pending='true']:disabled {{color:{p['red']};background:{p['red_bg']};border:1px solid {p['red']};}}
QPushButton[kind='secondary'] {{background:{secondary_bg};color:{secondary_text};border:1px solid {secondary_border};border-radius:10px;font-weight:600;font-size:12px;}}
QPushButton[kind='secondary']:hover {{background:{secondary_hover};border-color:{p['primary']};}}
QPushButton[kind='secondary']:focus {{border-color:{p['accent']};}}
QPushButton[kind='secondary']:disabled {{background:{glass_disabled};color:{p['disabled']};border-color:{action_disabled_border};}}
QToolButton {{background:transparent;border:1px solid transparent;border-radius:7px;padding:3px;}}
QToolButton:hover {{background:{glass_ctrl};}}
QToolButton:focus {{border-color:{p['accent']};}}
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
"""
