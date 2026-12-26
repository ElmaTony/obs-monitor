from __future__ import annotations

import errno
import math
import queue
import re
import sys
import threading
import webbrowser
from datetime import datetime

import qrcode
from PySide6.QtCore import (
    QEasingCurve, QEvent, QSize, Qt, QTimer, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QColor, QFont, QKeySequence, QPainter, QPixmap, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QDialog, QFormLayout,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

# Re-export theme and widget symbols so existing imports from desktop_ui stay compatible.
from desktop_theme import (  # noqa: F401
    PALETTES, _ICON_CACHE, _NOISE_CACHE, _VectorIconEngine, _blur_pixmap,
    _draw_vector_icon, _noise_tile, _paint_ambient_backdrop, _paint_card_shadow,
    _rgba, app_icon, build_stylesheet, icon,
)
from desktop_widgets import (  # noqa: F401
    ActivityDelegate, ActivityDialog, BrandMark, ChoiceCheck, GlassBackdrop,
    GlassCard, GlassComboBox, GlassDialog, GlassInset, GlassProgressBar,
    NumberField, PasswordField, QRCodeWidget, SegmentedThemeBar, ThemeOverlay,
    ToggleSwitch, ValidatedDoubleSpinBox, ValidatedSpinBox, _find_backdrop,
    _find_theme_owner, card, text,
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

_validate_obs_host = validate_obs_host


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
        self._address_probe_generation = 0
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
        self.workspace.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.workspace.setFocus()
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

    def _current_screen_geometry(self):
        screen = self.screen() or QApplication.primaryScreen()
        return screen.availableGeometry() if screen else None

    def _clear_backdrop_pointer(self, backdrop):
        if backdrop is None:
            return
        self._last_pointer_points.pop(backdrop, None)
        try:
            backdrop.set_pointer_pos(None)
        except RuntimeError:
            pass

    def _step_ambient(self):
        if self.closed or not self.isVisible() or self.isMinimized() or not animations_enabled():
            return
        windows = (self, self.settings_window, self.activity_window, self.help_window)
        if not any(w is not None and w.isVisible() and w.isActiveWindow() for w in windows):
            return
        self._ambient_phase = (self._ambient_phase + 0.036) % (math.pi * 2.0)
        self.workspace.set_ambient_state(phase=self._ambient_phase)
        for dlg in (self.settings_window, self.activity_window, self.help_window):
            if isinstance(dlg, GlassDialog) and dlg.isVisible():
                dlg.backdrop.set_ambient_state(phase=self._ambient_phase)

    def _apply_fixed_window_size(self, available=None):
        if available is None:
            available = self._current_screen_geometry()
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
        dark = p is PALETTES["dark"]
        active_color = "#ff906e" if dark else p["primary"]
        color = active_color if self.copy_button.isEnabled() else p["disabled_icon"]
        name = "check" if (self._copy_confirmed and self.copy_button.isEnabled()) else "copy"
        self.copy_button.setIcon(icon(name, color, 15))

    def _sync_mobile_status_style(self):
        p = getattr(self, "palette_values", PALETTES["light"])
        dark = p is PALETTES["dark"]
        if self.remote and self._known_addresses:
            color = p["accent"]
            bg = "#132436" if dark else "rgba(38,111,161,0.11)"
            bd = "#2a4f73" if dark else "rgba(38,111,161,0.28)"
        elif self.remote:
            color = p["amber"]
            bg = "#2a2113" if dark else "rgba(196,120,24,0.12)"
            bd = "#6a5126" if dark else "rgba(196,120,24,0.32)"
        elif self._remote_error:
            color = p["red"]
            bg = "#2f161f" if dark else "rgba(207,55,70,0.10)"
            bd = "#6f2a3c" if dark else "rgba(207,55,70,0.30)"
        else:
            color = p["muted"]
            bg = "#1e2129" if dark else "rgba(120,104,88,0.10)"
            bd = "#2f3441" if dark else "rgba(112,96,80,0.16)"
        self._set_cached_style(
            "mobile_status",
            self.mobile_status,
            f"color:{color};background:{bg};border:1px solid {bd};"
            "border-radius:10px;padding:2px 8px;font-size:11px;font-weight:600;",
        )

    def _action_icon_color(self, action, enabled, p, pending_action=None):
        if not enabled:
            active_pending = self._pending_action if pending_action is None else pending_action
            if active_pending == action:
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
            if self.theme_bar._animation is None:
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
        self.setStyleSheet(build_stylesheet(theme))
        self.brand_mark.update()
        self.qr_label.update()
        self.sound_switch.update()
        self.address_combo.update()
        for item in self.sound_vars.values():
            item.update()
        inactive_theme_color = p["muted"] if dark else "#4e453d"
        for name, b in self.theme_buttons.items():
            b.setChecked(name == theme)
            b.setIcon(icon("sun" if name == "light" else "moon", p["primary"] if name == theme else inactive_theme_color, 15))
        self.theme_bar.set_active_theme(theme, animate=bool(previous and previous is not PALETTES[theme]))
        self.settings_button.setIcon(icon("settings", p["text_secondary"], 15))
        self._update_copy_icon()
        self._sync_mobile_status_style()
        snap = self.controller.snapshot()
        remote_pending = snap.get("pending_action") if snap["busy"] else ""
        active_pending = self._pending_action or remote_pending or None
        for action, b in self.action_buttons.items():
            b.setIcon(icon(action, self._action_icon_color(action, b.isEnabled(), p, pending_action=active_pending), 15))
        preview_color = p["muted"] if dark else "#5a5047"
        for b in self.preview_buttons.values():
            b.setIcon(icon("resume", preview_color, 12))
        self.workspace.invalidate()
        for dlg in (self.settings_window, self.activity_window, self.help_window):
            if isinstance(dlg, GlassDialog):
                dlg.refresh_backdrop()
        self.activity_list.viewport().update()
        if self._activity_dialog_list is not None:
            try:
                self._activity_dialog_list.viewport().update()
            except RuntimeError:
                pass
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

    def leaveEvent(self, event):
        if not self.closed and hasattr(self, "workspace"):
            self._clear_backdrop_pointer(self.workspace)
        super().leaveEvent(event)

    def _is_owned_window(self, widget):
        node = widget
        while node is not None:
            if node is self:
                return True
            node = node.parentWidget()
        return False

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
                    local_pt = event.position().toPoint()
                    if watched is backdrop:
                        pos = local_pt
                    elif backdrop.isAncestorOf(watched):
                        pos = watched.mapTo(backdrop, local_pt)
                    else:
                        pos = backdrop.mapFromGlobal(watched.mapToGlobal(local_pt))
                    prev = self._last_pointer_points.get(backdrop)
                    if prev is None or abs(pos.x() - prev.x()) >= 2 or abs(pos.y() - prev.y()) >= 2:
                        self._last_pointer_points[backdrop] = pos
                        backdrop.set_pointer_pos(pos)
            except RuntimeError:
                pass
        elif isinstance(watched, (QMainWindow, QDialog)) and self._is_owned_window(watched):
            if etype in (QEvent.Type.Show, QEvent.Type.WindowActivate, QEvent.Type.WindowDeactivate):
                if etype == QEvent.Type.WindowDeactivate and not self.closed:
                    try:
                        backdrop = self.workspace if watched is self else getattr(watched, "backdrop", None)
                        self._clear_backdrop_pointer(backdrop)
                    except RuntimeError:
                        pass
                self._sync_title_bars(self._title_colors, force=True)
                QTimer.singleShot(0, self, lambda: self._sync_title_bars(self._title_colors, force=True))
            elif etype in (QEvent.Type.Leave, QEvent.Type.Hide) and not self.closed:
                try:
                    backdrop = self.workspace if watched is self else getattr(watched, "backdrop", None)
                    self._clear_backdrop_pointer(backdrop)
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
            self.activity_list.doItemsLayout()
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
        if self.closed:
            return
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
        remote_pending = state.get("pending_action") if state["busy"] else ""
        active_pending = self._pending_action or remote_pending or None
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
        badge_idle_bg = "#1e2129" if dark else "rgba(120,104,88,0.11)"
        badge_idle_border = "#2f3441" if dark else "rgba(112,96,80,0.16)"
        badge_live_bg = "#132436" if dark else "rgba(38,111,161,0.12)"
        badge_live_border = "#2a4f73" if dark else "rgba(38,111,161,0.30)"
        badge_stale_bg = "#2a2113" if dark else "rgba(196,120,24,0.13)"
        badge_stale_border = "#6a5126" if dark else "rgba(196,120,24,0.34)"
        badge_off_bg = "#2f161f" if dark else "rgba(207,55,70,0.09)"
        badge_off_border = "#6f2a3c" if dark else "rgba(207,55,70,0.28)"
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
            "amber": "#2a2113" if dark else "rgba(196,120,24,0.13)",
            "red": "#311620" if dark else "rgba(207,55,70,0.12)",
            "accent": badge_live_bg,
        }
        state_bd_map = {
            "amber": "#6a5126" if dark else "rgba(196,120,24,0.34)",
            "red": "#7d2c40" if dark else "rgba(207,55,70,0.34)",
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
        should_show_muted = not state["sound_enabled"]
        if self.sound_muted_label.isHidden() == should_show_muted:
            self.sound_muted_label.setVisible(should_show_muted)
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
            is_pending = "true" if (active_pending == action and (self._busy or state["busy"])) else "false"
            pending_changed = b.property("pending") != is_pending
            if pending_changed:
                b.setProperty("pending", is_pending)
                b.style().unpolish(b)
                b.style().polish(b)
            if b.isEnabled() != enabled or pending_changed:
                b.setEnabled(enabled)
                b.setIcon(icon(action, self._action_icon_color(action, enabled, p, pending_action=active_pending), 15))
        if active_pending in LABELS and (self._busy or state["busy"]):
            if self._busy:
                cmd_text = f"正在确认{LABELS[active_pending]}…"
            else:
                cmd_text = f"手机正在确认{LABELS[active_pending]}…"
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
        self._address_probe_generation += 1
        self._address_probe_running = False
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
        generation = self._address_probe_generation

        def discover():
            try:
                addresses = lan_addresses()
            except Exception:
                addresses = []
            try:
                if not self.closed:
                    self.addresses_ready.emit((generation, addresses))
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
        # Re-selecting the already active address without switching IP must not lock manual selection.
        if not self._address_manually_selected and self._last_remote_endpoint and selected == self._last_remote_endpoint[0]:
            return
        self._address_manually_selected = True
        if endpoint != self._last_remote_endpoint:
            self._last_remote_endpoint = endpoint
            self._reset_copy_link_feedback()

    def _on_addresses_ready(self, payload):
        if self.closed:
            return
        if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[0], int):
            generation, addresses = payload
            if generation != self._address_probe_generation:
                return
        else:
            addresses = payload
        self._address_probe_running = False
        if not self.remote:
            return
        first_probe = not self._address_probed
        self._address_probed = True
        if addresses != self._known_addresses or first_probe:
            self._known_addresses = list(addresses)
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
            self.qr_label.set_error_state(False)
            self._refresh_qr()
            self.qr_label.setToolTip("同一局域网下使用手机扫码即可连接")
        elif self.remote:
            self.mobile_status.setText("无局域网" if self._address_probed else "等待网络")
            self.qr_label.set_error_state(False)
            self._qr_cache = (None, None)
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText("未检测到局域网\n请连接 Wi-Fi 或网线" if self._address_probed else "正在发现局域网\n请确认已连网")
            self.qr_label.setToolTip("请确认电脑已接入局域网；连网后会自动刷新二维码")
        else:
            self.mobile_status.setText("启动失败" if self._remote_error else "未开启")
            self.qr_label.set_error_state(bool(self._remote_error))
            self._qr_cache = (None, None)
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText(error)
            self.qr_label.setToolTip(error)
        self._sync_mobile_status_style()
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
        if obs_changed and (self._busy or self.controller.snapshot()["busy"]):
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
            self._address_probe_generation += 1
            self._address_probe_running = False
            old, self.remote = self.remote, prepared
            if old:
                old.stop()
            self._remote_error = ""
            if not self.remote:
                self._known_addresses = []
                self._address_probed = False
                self._address_manually_selected = False
            elif not self._known_addresses:
                self._address_probed = False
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
        if answer != QMessageBox.StandardButton.Yes or self.closed:
            return False
        try:
            if self.remote:
                self.remote.reset_pairing()
            else:
                if self.pairing_identity is None:
                    self.pairing_identity = PairingIdentity.persistent()
                self.pairing_identity.rotate()
        except (OSError, ValueError) as exc:
            warn_parent = self.settings_window if (self.settings_window and self.settings_window.isVisible()) else self
            QMessageBox.warning(warn_parent, "配对未重置", str(exc))
            return False
        if self.remote:
            self._refresh_qr()
        self._reset_copy_link_feedback()
        self._log("手机配对已重置，旧链接失效；请使用新链接或二维码连接。", level="amber")
        return True

    def open_settings(self):
        if self.closed:
            return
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
        available = self._current_screen_geometry()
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
        host.setPlaceholderText("默认 127.0.0.1")
        host.setAccessibleName("OBS 地址")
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
        reset_feedback_timer = QTimer(reset_pairing)
        reset_feedback_timer.setSingleShot(True)
        reset_feedback_timer.timeout.connect(lambda: reset_pairing.setText("重置所有手机配对"))

        def on_reset_pairing():
            if self.reset_phone_pairing() and not self.closed and self.settings_window is dialog:
                try:
                    reset_pairing.setText("已重置 · 旧链接已失效")
                    reset_feedback_timer.start(2000)
                except RuntimeError:
                    pass

        reset_pairing.clicked.connect(on_reset_pairing)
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
                    normalized = spin._normalized_valid_text()
                    if normalized is not None and spin.lineEdit().text() != normalized:
                        spin.lineEdit().setText(normalized)
                if alert_enabled.isChecked():
                    normalized_threshold = threshold._normalized_valid_text()
                    if normalized_threshold is not None and threshold.lineEdit().text() != normalized_threshold:
                        threshold.lineEdit().setText(normalized_threshold)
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
                if not self.closed and self.settings_window is dialog and dialog.isVisible() and error_widget is not None:
                    try:
                        scroll.ensureWidgetVisible(error_widget)
                        error_widget.setFocus()
                        error_widget.selectAll()
                    except RuntimeError:
                        pass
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
        if self.closed:
            return
        if self.help_window:
            self.help_window.backdrop.set_ambient_state(mode=self._ambient_mode, phase=self._ambient_phase)
            self.help_window.refresh_backdrop()
            available = self._current_screen_geometry()
            natural_height = getattr(self.help_window, "_natural_height", self.help_window.sizeHint().height())
            target_height = natural_height
            if available is not None and available.height() > 0:
                target_height = min(natural_height, max(320, available.height() - 48))
            if self.help_window.height() != target_height:
                self.help_window.setFixedSize(448, target_height)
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

        help_scroll = QScrollArea()
        help_scroll.setWidgetResizable(True)
        help_scroll.setFrameShape(QFrame.Shape.NoFrame)
        help_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        help_scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;border:0;}")
        help_content = QWidget()
        help_content.setStyleSheet("background:transparent;")
        help_content_layout = QVBoxLayout(help_content)
        help_content_layout.setContentsMargins(4, 2, 4, 6)
        help_content_layout.setSpacing(0)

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
        help_content_layout.addWidget(guide_card)
        help_scroll.setWidget(help_content)

        def _refresh_help_scroll_glass():
            dialog.backdrop.update()
            guide_card.update()

        help_scroll.verticalScrollBar().valueChanged.connect(_refresh_help_scroll_glass)
        layout.addWidget(help_scroll, 1)

        ok_button = QPushButton("知道了")
        ok_button.setProperty("action", "start")
        ok_button.setFixedHeight(38)
        ok_button.setAutoDefault(True)
        ok_button.setDefault(True)
        ok_button.setCursor(Qt.CursorShape.PointingHandCursor)
        ok_button.clicked.connect(dialog.accept)
        layout.addWidget(ok_button)
        dialog.finished.connect(lambda *_: self._finish_theme_transition())
        # Compute natural non-scrolling height cleanly from inner content + chrome.
        help_content.setFixedWidth(408)
        help_content.adjustSize()
        content_height = help_content.sizeHint().height()
        help_content.setMinimumWidth(0)
        help_content.setMaximumWidth(16777215)
        head_height = head.sizeHint().height()
        natural_height = content_height + head_height + ok_button.height() + 18 + 16 + 24 + 8
        dialog._natural_height = natural_height
        available = self._current_screen_geometry()
        target_height = natural_height
        if available is not None and available.height() > 0:
            target_height = min(natural_height, max(320, available.height() - 48))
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
