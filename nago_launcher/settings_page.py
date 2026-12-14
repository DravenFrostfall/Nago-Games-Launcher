"""SettingsPage and its panel widgets."""

import os
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, QPoint, QRectF, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import (
    QBrush, QColor, QCursor, QDesktopServices, QFontMetrics, QIcon, QPainter,
    QPainterPath, QPen,
)
from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QScrollBar, QSizePolicy, QSlider,
    QStackedWidget, QVBoxLayout, QWidget,
)

from .licenses import ensure_tool_licenses
from .common import PREFIXES_PATH
from .logs import _NAGOLog
from .db import load_config, merge_save_config
from .gog import (
    gog_extract_code, gog_is_logged_in, GOG_LOGIN_URL, gog_logout, GOG_REDIRECT_RE,
)
from .theme import (
    _apply_stylesheet, _current_theme, _t, ACCENT_COLORS, DARK_TOKENS,
    DEFAULT_ACCENT, LIGHT_TOKENS,
)
from .icons import ph_icon
from .widgets_base import _HairLine, NAGOCheckBox, NAGOMessageBox
from .prefix import (
    _invalidate_umu_version_cache, find_umu_run, get_umu_version, NAGO_MANAGED_ENV,
    parse_env_lines, umu_install_kind,
)
from .tools import (
    _invalidate_comet_version_cache, _invalidate_ludusavi_version_cache,
    _invalidate_winetricks_version_cache, CometInstallWorker,
    CometLatestVersionWorker, get_comet_version, get_ludusavi_version,
    get_winetricks_version, GOGLoginWorker, ludusavi_install_kind,
    LudusaviInstallWorker, LudusaviLatestVersionWorker,
    LudusaviManifestUpdateWorker, UmuInstallWorker, UmuLatestVersionWorker,
    UmuVersionSubprocessWorker, winetricks_install_kind, WinetricksInstallWorker,
)
from .backup_engine import manifest_checked_now
from .optiscaler import (
    get_optiscaler_version, OptiScalerInstallWorker, OptiScalerLatestVersionWorker,
    optiscaler_update_text, get_asi_loader_version, ASILoaderInstallWorker,
    ASILoaderLatestVersionWorker,
    get_optipatcher_version, OptiPatcherInstallWorker,
    OptiPatcherLatestVersionWorker,
)
from .combos import NAGOComboBox, ProtonComboBox
from .widgets import _SegTab, _tight_btn, _v2_segbar, _v2_segbar_restyle, seg_radios, seg_radios_restyle
from .game_dialog import GameDialog
from . import theme as theme_mod  # live settings: read as theme_mod.NAME so changes are seen
from . import prefix  # live settings: read as prefix.NAME so changes are seen
from . import tooltips as tips


# segment under the active tab button, creating a seamless connected look.
class _ElidedLabel(QLabel):
    """QLabel that elides with an ellipsis instead of clipping mid-word.

    For labels that share one row with a stretchy sibling and therefore cannot
    wrap — wrapping grows the row's height, not its width, which makes the
    whole card jump every time the text changes. Keeps the untruncated string
    and re-elides on every resize, so it is correct at any dialog width rather
    than only at the width it happened to be measured at.

    Horizontal size policy is Ignored so the label never pushes the row wider
    than the layout allotted it; that is also what stops _apply_elide's
    setText from re-triggering resizeEvent and recursing.
    """

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full_text = text or ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Preferred)
        self._apply_elide()

    def setText(self, text: str):
        self._full_text = text or ""
        self._apply_elide()


    def _apply_elide(self):
        w = self.width()
        if w <= 0:
            QLabel.setText(self, self._full_text)
            return
        QLabel.setText(self, QFontMetrics(self.font()).elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, w))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._apply_elide()


class _IslandPanel(QWidget):
    """
    Contains:
      - A tab bar widget (QPushButtons) at the top
      - An island QFrame below it (content area, no QSS border)
    Draws the island border itself in paintEvent, skipping the segment
    directly under the active tab button.
    """
    RADIUS  = 12.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active_idx  = 0
        self._tab_btns: list = []   # filled by SettingsPage
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)

    def _theme_colors(self):
        """Return (bg, border, page_bg) QColors appropriate for the current theme."""
        theme = _current_theme()
        if theme == "light":
            return (
                QColor(LIGHT_TOKENS["__T_ISLAND_BG__"]),   # island BG
                QColor("#c8c8d0"),   # border     — matches __T_BORDER__ light
                QColor("#f0f0f3"),   # page BG    — matches __T_BG__ light (erase color)
            )
        return (
            QColor(DARK_TOKENS["__T_ISLAND_BG__"]),    # island BG
            QColor(DARK_TOKENS["__T_BORDER__"]),   # border
            QColor(DARK_TOKENS["__T_BG__"]),       # page BG (erase color)
        )

    # ── Layout ───────────────────────────────────────────────────────────────
    def setup(self, tab_bar: QWidget, island: QFrame):
        self._tab_bar = tab_bar
        self._island  = island
        tab_bar.setParent(self)
        island.setParent(self)
        # Strip all QSS styling — background and border are painted by us
        island.setObjectName("settingsIsland")
        island.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        island.setAutoFillBackground(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._do_layout()

    def _tab_bar_height(self) -> int:
        th = self._tab_bar.sizeHint().height()
        return th if th > 10 else 38

    def sizeHint(self):
        # Content-based hint: tab bar + island content + 1px border seam.
        # Required because the panel does manual child geometry (no layout),
        # so Qt would otherwise report a useless default hint — with stretch 0
        # in the page layout the panel would collapse.
        if not hasattr(self, "_island"):
            return super().sizeHint()
        ih = self._island.sizeHint().height()
        w  = max(self._island.sizeHint().width(), self._tab_bar.sizeHint().width())
        return QSize(w, self._tab_bar_height() + ih + 1)

    def _do_layout(self):
        w  = self.width()
        h  = self.height()
        th = self._tab_bar_height()
        self._tab_bar.setGeometry(0, 0, w, th)
        # Island starts 1px into the tab bar so our painted border
        # sits exactly at the tab bar bottom edge
        self._island.setGeometry(1, th, w - 2, h - th - 1)
        self._tab_bar.raise_()
        self.update()   # repaint border

    def set_active_tab(self, idx: int):
        self._active_idx = idx
        self.update()

    # ── Paint ─────────────────────────────────────────────────────────────────
    def paintEvent(self, _event):
        if not hasattr(self, '_island'):
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        island_bg, border_col, page_bg = self._theme_colors()
        th = self._tab_bar_height()
        w  = self.width()
        h  = self.height()

        # The border rect — sits around the island area
        border_rect = QRectF(0.5, th - 0.5, w - 1, h - th - 0.5)

        # ── Draw rounded border — top-left flat when first tab is active ──────
        tl = 0.0 if self._active_idx == 0 else self.RADIUS
        path = QPainterPath()
        # Manually build path with per-corner radii
        r = border_rect
        path.moveTo(r.left() + tl, r.top())
        path.lineTo(r.right() - self.RADIUS, r.top())
        path.arcTo(QRectF(r.right() - self.RADIUS*2, r.top(), self.RADIUS*2, self.RADIUS*2), 90, -90)
        path.lineTo(r.right(), r.bottom() - self.RADIUS)
        path.arcTo(QRectF(r.right() - self.RADIUS*2, r.bottom() - self.RADIUS*2, self.RADIUS*2, self.RADIUS*2), 0, -90)
        path.lineTo(r.left() + self.RADIUS, r.bottom())
        path.arcTo(QRectF(r.left(), r.bottom() - self.RADIUS*2, self.RADIUS*2, self.RADIUS*2), 270, -90)
        path.lineTo(r.left(), r.top() + tl)
        if tl > 0:
            path.arcTo(QRectF(r.left(), r.top(), tl*2, tl*2), 180, -90)
        path.closeSubpath()
        # Fill background first, then stroke border on top
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(island_bg))
        p.drawPath(path)

        pen = QPen(border_col, 1.0)
        pen.setCosmetic(True)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        # ── Erase top border segment under active tab button ──────────────────
        # Find the active button's x extent in our coordinate space
        if self._tab_btns:
            try:
                btn, _ = self._tab_btns[self._active_idx]
                bx = btn.mapTo(self, QPoint(0, 0)).x()
                bw = btn.width()
                # Erase with page background color, no AA, 2px pen to fully
                # cover the 1px antialiased border line
                p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
                erase_pen = QPen(page_bg, 2.0)
                erase_pen.setCosmetic(True)
                p.setPen(erase_pen)
                # +RADIUS on left to skip the rounded corner of the island,
                # but only when first tab is active (left edge)
                left_pad  = int(self.RADIUS) if self._active_idx == 0 else 2
                right_pad = 2
                p.drawLine(bx + left_pad, th - 1, bx + bw - right_pad, th - 1)
            except (IndexError, RuntimeError):
                pass

        p.end()


# ── Settings Page ──────────────────────────────────────────────────────────────
class SettingsPage(QWidget):
    config_saved = pyqtSignal(dict)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self._build()

    def _build(self):
        # ── Outer page padding ────────────────────────────────────────────────
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 0, 24, 20)
        outer.setSpacing(0)

        # ── Island panel — owns tab bar + island, draws border in paintEvent ──
        self._panel = _IslandPanel()
        outer.addWidget(self._panel, 1)

        # ── Tab bar ───────────────────────────────────────────────────────────
        tab_bar_widget = QWidget()
        tab_bar_widget.setObjectName("settingsTabBar")
        tab_bar_layout = QHBoxLayout(tab_bar_widget)
        tab_bar_layout.setContentsMargins(0, 0, 4, 0)
        tab_bar_layout.setSpacing(2)

        # ── Island ────────────────────────────────────────────────────────────
        island = QFrame()
        island.setObjectName("settingsIsland")
        island.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        island_layout = QVBoxLayout(island)
        island_layout.setContentsMargins(0, 0, 0, 0)
        island_layout.setSpacing(0)

        self._panel.setup(tab_bar_widget, island)

        # ── Stacked pages ─────────────────────────────────────────────────────
        self._stack = QStackedWidget()
        island_layout.addWidget(self._stack, 1)

        # Build tab buttons + pages
        self._tab_btns = []   # list of (QPushButton, icon_name)

        def _add_tab(icon_name: str, label: str, page_widget: QWidget):
            idx = self._stack.count()
            self._stack.addWidget(page_widget)
            btn = QPushButton(f"  {label}")
            btn.setObjectName("settingsTabBtn")
            btn.setCheckable(True)
            btn.setIcon(ph_icon(icon_name, 15, _t("#7e7e88", "#71717a")))
            btn.setIconSize(QSize(15, 15))
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda checked, i=idx: self._switch_tab(i))
            tab_bar_layout.addWidget(btn)
            self._tab_btns.append((btn, icon_name))

        # ── TAB 1: Appearance ─────────────────────────────────────────────────
        appearance_page = QWidget()
        ap = QVBoxLayout(appearance_page)
        ap.setContentsMargins(24, 14, 24, 0)
        ap.setSpacing(12)
        ap.setAlignment(Qt.AlignmentFlag.AlignTop)

        # ── Row 1: Accent Color (left) + Card Size (right) ───────────────────
        top_row = QHBoxLayout()
        top_row.setSpacing(12)

        # Accent color
        accent_frame = QFrame()
        accent_frame.setObjectName("settingsSection")
        accent_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        accent_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        av2 = QVBoxLayout(accent_frame)
        av2.setContentsMargins(12, 10, 12, 10)
        av2.setSpacing(10)
        av2.addWidget(self._section_label("Accent Color"))
        self._accent_color          = self.config.get("accent_color", DEFAULT_ACCENT)
        self._accent_btns = []
        swatch_row = QHBoxLayout()
        swatch_row.setSpacing(8)
        swatch_row.setAlignment(Qt.AlignmentFlag.AlignLeft)
        _swatch_sel_brd = "#18181b" if self.config.get("theme", "dark") == "light" else "#ffffff"
        for hex_color in ACCENT_COLORS:
            sb = QPushButton()
            sb.setFixedSize(24, 24)
            sb.setStyleSheet(
                f"background:{hex_color}; border-radius:5px; border:2px solid "
                f"{_swatch_sel_brd if hex_color == self._accent_color else 'transparent'};")
            sb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            sb.clicked.connect(lambda checked, c=hex_color: self._pick_accent(c))
            swatch_row.addWidget(sb)
            self._accent_btns.append((hex_color, sb))
        swatch_row.addStretch()
        av2.addLayout(swatch_row)
        top_row.addWidget(accent_frame, 1)

        # Card size — lives inside the Accent Color card, below the swatches
        _acc_sep1 = _HairLine()
        _acc_sep1.setFrameShape(QFrame.Shape.HLine)
        _acc_sep1.setObjectName("settingsSep")
        _acc_sep1.setFixedHeight(1)
        av2.addWidget(_acc_sep1)
        av2.addWidget(self._section_label("Card Size"))
        self._card_size_slider = QSlider(Qt.Orientation.Horizontal)
        self._card_size_slider.setMinimum(140)
        self._card_size_slider.setMaximum(280)
        self._card_size_slider.setSingleStep(1)
        self._card_size_slider.setPageStep(10)
        self._card_size_slider.setValue(int(self.config.get("card_width", theme_mod.CARD_W)))
        self._card_size_slider.setTickPosition(QSlider.TickPosition.NoTicks)
        self._card_size_slider.setToolTip(tips.CARD_SIZE)
        self._card_size_val = QLabel(f"{self._card_size_slider.value()}px")
        self._card_size_val.setObjectName("cardSizeVal")
        self._card_size_val.setFixedWidth(42)
        slider_row = QHBoxLayout()
        slider_row.setSpacing(10)
        slider_row.addWidget(self._card_size_slider, 1)
        slider_row.addWidget(self._card_size_val)
        av2.addLayout(slider_row)
        def _update_card_size_label(v: int):
            self._card_size_val.setText(f"{v}px")
            accent = self.config.get("accent_color", DEFAULT_ACCENT)
            if v == 180:
                self._card_size_val.setStyleSheet(f"color: {accent}; font-size: 12px; font-weight: 700;")
            else:
                self._card_size_val.setStyleSheet(f"color: {_t('#7e7e88', '#71717a')}; font-size: 12px; font-weight: 400;")
        def _on_card_size_changed(v: int):
            _update_card_size_label(v)
        self._card_size_slider.valueChanged.connect(_on_card_size_changed)
        _update_card_size_label(self._card_size_slider.value())
        self._update_card_size_label = _update_card_size_label

        # Appearance checkboxes — moved here from the footer save row. Created
        # early (footer code no longer owns them) and laid out in one row.
        _acc_sep2 = _HairLine()
        _acc_sep2.setFrameShape(QFrame.Shape.HLine)
        _acc_sep2.setObjectName("settingsSep")
        _acc_sep2.setFixedHeight(1)
        av2.addWidget(_acc_sep2)
        self._show_play_btn_chk = NAGOCheckBox("Show play button")
        self._show_play_btn_chk.setChecked(bool(self.config.get("show_play_button", True)))
        self._show_rating_chk = NAGOCheckBox("Show rating")
        self._show_rating_chk.setChecked(bool(self.config.get("show_rating", True)))
        self._show_play_btn_chk.setToolTip(tips.PLAY_BUTTON)
        self._show_rating_chk.setToolTip(tips.RATING)
        self._light_theme_chk = NAGOCheckBox("Light theme")
        self._light_theme_chk.setChecked(self.config.get("theme", "dark") == "light")
        chk_row = QHBoxLayout()
        chk_row.setSpacing(12)
        chk_row.addWidget(self._show_play_btn_chk)
        chk_row.addWidget(self._show_rating_chk)
        chk_row.addWidget(self._light_theme_chk)
        chk_row.addStretch()
        av2.addLayout(chk_row)

        # Tools card is added to top_row further down (built after the helpers
        # it needs) — accent card first, tools card second.
        ap.addLayout(top_row)

        # ── Row 2: Default Proton ─────────────────────────────────────────────
        proton_frame = QFrame()
        proton_frame.setObjectName("settingsSection")
        proton_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        proton_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        pv = QVBoxLayout(proton_frame)
        pv.setSpacing(8)
        pv.setContentsMargins(12, 10, 12, 10)
        # Build the selector first so the count pill can read its install list —
        # single source of truth shared with _refresh_proton_count_pill.
        self.proton_selector = ProtonComboBox(self.config.get("default_proton", ""), horizontal=False, config=self.config)
        self.proton_selector.size_changed.connect(self._refresh_proton_count_pill)
        self.proton_selector.hint_lbl.hide()  # count pill in the card header replaces it
        proton_title_row = QHBoxLayout()
        proton_title_row.setContentsMargins(0, 0, 0, 0)
        proton_title_row.setSpacing(8)
        proton_title_row.addWidget(self._section_label("Default Proton Version"))
        self._count_pill = self._make_count_pill_settings(len(self.proton_selector._installs))
        proton_title_row.addWidget(self._count_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        proton_title_row.addStretch()
        pv.addLayout(proton_title_row)

        pv.addWidget(self.proton_selector)

        # ── Row 3: Wine Prefixes Location ─────────────────────────────────────
        prefix_frame = QFrame()
        prefix_frame.setObjectName("settingsSection")
        prefix_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        prefix_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        pfv = QVBoxLayout(prefix_frame)
        pfv.setSpacing(6)
        pfv.setContentsMargins(12, 10, 12, 10)
        pfv_hdr = QHBoxLayout()
        pfv_hdr.addWidget(self._section_label("Wine Prefixes Location"))
        pfv_hdr.addStretch()
        pfv_hint = QLabel("Empty = default inside NAGO folder")
        pfv_hint.setObjectName("fieldHint")
        pfv_hdr.addWidget(pfv_hint)
        pfv.addLayout(pfv_hdr)
        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        self.prefix_path_input = QLineEdit(self.config.get("prefixes_path", ""))
        self.prefix_path_input.setObjectName("dlgInput")
        self.prefix_path_input.setPlaceholderText(str(PREFIXES_PATH))
        path_row.addWidget(self.prefix_path_input)
        browse_btn = QPushButton("Browse")
        browse_btn.setObjectName("secondary")
        browse_btn.setFixedWidth(80)
        browse_btn.clicked.connect(self._browse_prefix_path)
        path_row.addWidget(browse_btn)
        clear_btn = QPushButton("Reset")
        clear_btn.setObjectName("secondary")
        clear_btn.setFixedWidth(80)
        clear_btn.clicked.connect(lambda: self.prefix_path_input.setText(""))
        path_row.addWidget(clear_btn)
        pfv.addLayout(path_row)

        # ── Row 2: Wine Prefixes (full width) ────────────────────────────────
        row2 = QHBoxLayout()
        row2.setSpacing(12)
        row2.addWidget(prefix_frame, 1)
        ap.addLayout(row2)

        # ── Row 3: System Tray (left) + Default Proton (right) ───────────────
        row3 = QHBoxLayout()
        row3.setSpacing(12)
        ap.addLayout(row3)
        _compat_btn_ss = "padding: 4px 10px;"

        def _vsep(height: int = 22):
            # NOT settingsSep — that rule pins max-height:1px, which flattens a
            # vertical separator to a 1x1 dot no matter what setFixedSize says.
            s = QFrame()
            s.setObjectName("settingsVSep")
            s.setFixedSize(1, height)
            return s

        def _pill_lbl(text="", width=110):
            l = QLabel(text)
            l.setObjectName("settingsPill")
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            l.setFixedWidth(width)
            l.setFixedHeight(20)
            # No contentsMargins — horizontal breathing room is QSS padding
            # (padding: 1px 10px on #settingsPill). contentsMargins is
            # subtracted from the QLabel text-draw rect and caused clipping;
            # QSS padding is not. 12-07.
            return l

        # System Tray card — lives beside Wine Prefixes in row3
        tray_frame = QFrame()
        tray_frame.setObjectName("settingsSection")
        tray_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        tray_frame.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        tv = QVBoxLayout(tray_frame)
        tv.setSpacing(0)
        tv.setContentsMargins(0, 0, 0, 0)

        tray_inner = QWidget()
        tray_inner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        tr = QVBoxLayout(tray_inner)
        tr.setContentsMargins(12, 10, 12, 10)
        tr.setSpacing(8)
        tr.addWidget(self._section_label("System Tray"))
        self._tray_on_game_run = NAGOCheckBox("Send to tray on launch")
        self._tray_on_game_run.setChecked(bool(self.config.get("tray_on_game_run", False)))
        tr.addWidget(self._tray_on_game_run)
        self._tray_on_close = NAGOCheckBox("Send to tray on close")
        self._tray_on_close.setChecked(bool(self.config.get("tray_on_close", False)))
        self._tray_on_game_run.setToolTip(tips.TRAY_ON_LAUNCH)
        self._tray_show_on_exit = NAGOCheckBox("Restore on exit")
        self._tray_show_on_exit.setChecked(bool(self.config.get("tray_show_on_exit", True)))
        self._tray_show_on_exit.setToolTip(tips.TRAY_SHOW_ON_EXIT)
        self._tray_show_on_exit.setEnabled(self._tray_on_game_run.isChecked())
        self._tray_on_game_run.toggled.connect(self._tray_show_on_exit.setEnabled)
        self._tray_on_close.setToolTip(tips.TRAY_ON_CLOSE)
        tr.addWidget(self._tray_on_close)
        tv.addWidget(tray_inner)
        # Shown only on the v2 Wine & Proton page.
        self._pg_shader_cache_chk = NAGOCheckBox("Per-game shader cache")
        self._pg_shader_cache_chk.setChecked(bool(self.config.get("per_game_shader_cache", False)))
        # Program scaling: one rule for Run in prefix, installers and Utilities
        # (never games). Saved with Save. See wine_reg._scale_dpi.
        self._scale_combo = NAGOComboBox()
        self._scale_combo.setObjectName("dlgCombo")
        for _lbl, _val in (("Match display", "auto"), ("125%", "120"), ("150%", "144"),
                           ("175%", "168"), ("200%", "192"), ("Off", "off")):
            self._scale_combo.addItem(_lbl, userData=_val)
        self._scale_combo.setFixedWidth(160)
        self._scale_combo.setToolTip(tips.PREFIX_SCALE)
        self._set_scale_combo(self.config)

        row3.addWidget(tray_frame, 0)
        row3.addWidget(proton_frame, 1)

        # ── Tools card (umu-launcher + Winetricks grouped) ────────────────────
        tools_frame = QFrame()
        tools_frame.setObjectName("settingsSection")
        tools_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        tools_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        tools_layout = QVBoxLayout(tools_frame)
        tools_layout.setContentsMargins(0, 0, 0, 0)
        tools_layout.setSpacing(0)

        # umu-launcher row
        umu_row_w = QWidget()
        umu_row_w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        umu_row = QHBoxLayout(umu_row_w)
        umu_row.setContentsMargins(12, 10, 12, 10)
        umu_row.setSpacing(10)
        umu_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        _lbl = self._section_label("umu-launcher")
        _lbl.setFixedWidth(100)
        umu_row.addWidget(_lbl)
        self._umu_ver_pill = _pill_lbl(width=70)
        self._umu_ver_pill.setMinimumWidth(70)
        self._umu_ver_pill.setMaximumWidth(180)
        self._umu_ver_pill.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        umu_row.addStretch()
        umu_row.addWidget(self._umu_ver_pill)
        self._umu_install_btn = QPushButton()
        self._umu_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._umu_install_btn.setObjectName("compatBtn")
        self._umu_install_btn.setFixedWidth(36)
        self._umu_install_btn.setToolTip(tips.update("umu-launcher"))
        self._umu_install_btn.clicked.connect(self._on_umu_btn)
        umu_row.addWidget(self._umu_install_btn)
        tools_layout.addWidget(umu_row_w)

        # divider between rows
        _tools_sep = _HairLine()
        _tools_sep.setFrameShape(QFrame.Shape.HLine)
        _tools_sep.setObjectName("settingsSep")
        _tools_sep.setFixedHeight(1)
        tools_layout.addWidget(_tools_sep)

        # Winetricks row
        wt_row_w = QWidget()
        wt_row_w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        wt_row = QHBoxLayout(wt_row_w)
        wt_row.setContentsMargins(12, 10, 12, 10)
        wt_row.setSpacing(10)
        wt_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        _lbl = self._section_label("Winetricks")
        _lbl.setFixedWidth(100)
        wt_row.addWidget(_lbl)
        self._wt_ver_pill = _pill_lbl(width=110)
        self._wt_ver_pill.setMinimumWidth(70)
        self._wt_ver_pill.setMaximumWidth(180)
        self._wt_ver_pill.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        wt_row.addStretch()
        wt_row.addWidget(self._wt_ver_pill)
        self._wt_install_btn = QPushButton()
        self._wt_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._wt_install_btn.setObjectName("compatBtn")
        self._wt_install_btn.setFixedWidth(36)
        self._wt_install_btn.setToolTip(tips.update("Winetricks"))
        self._wt_install_btn.clicked.connect(self._install_winetricks)
        wt_row.addWidget(self._wt_install_btn)
        self._wt_status_lbl = QLabel()
        self._wt_status_lbl.hide()
        tools_layout.addWidget(wt_row_w)

        # divider before Ludusavi row
        _tools_sep2 = _HairLine()
        _tools_sep2.setFrameShape(QFrame.Shape.HLine)
        _tools_sep2.setObjectName("settingsSep")
        _tools_sep2.setFixedHeight(1)
        tools_layout.addWidget(_tools_sep2)

        # Ludusavi row
        lud_row_w = QWidget()
        lud_row_w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        lud_row = QHBoxLayout(lud_row_w)
        lud_row.setContentsMargins(12, 10, 12, 10)
        lud_row.setSpacing(10)
        lud_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        _lbl = self._section_label("Ludusavi")
        _lbl.setFixedWidth(100)
        lud_row.addWidget(_lbl)
        self._lud_ver_pill = _pill_lbl(width=110)
        self._lud_ver_pill.setMinimumWidth(70)
        self._lud_ver_pill.setMaximumWidth(180)
        self._lud_ver_pill.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        lud_row.addStretch()
        lud_row.addWidget(self._lud_ver_pill)
        self._lud_install_btn = QPushButton()
        self._lud_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._lud_install_btn.setObjectName("compatBtn")
        self._lud_install_btn.setFixedWidth(36)
        self._lud_install_btn.setToolTip(tips.install("Ludusavi"))
        self._lud_install_btn.clicked.connect(self._on_lud_btn)
        lud_row.addWidget(self._lud_install_btn)
        # Update Database button — refreshes the manifest (game-save database),
        # separate from the binary update above. database-icon to distinguish it.
        self._lud_status_lbl = QLabel()
        self._lud_status_lbl.hide()
        tools_layout.addWidget(lud_row_w)

        top_row.addWidget(tools_frame, 1)

        # Steam Web API hidden — stub keeps _save/_load from crashing
        self.steam_key_input = QLineEdit(self.config.get("steam_api_key", ""))
        self.steam_key_input.hide()


        _add_tab("note-pencil", "General", appearance_page)

        # ── TAB 2: Compatibility (hidden — cards moved to General tab) ────────
        compat_page = QWidget()
        _add_tab("flask", "Compatibility", compat_page)
        # Hide the button but keep the page in the stack so Advanced = index 2
        self._tab_btns[-1][0].setVisible(False)

        # ── TAB 3: Advanced ───────────────────────────────────────────────────
        advanced_page = QWidget()
        advp = QVBoxLayout(advanced_page)
        advp.setContentsMargins(24, 14, 24, 20)
        advp.setSpacing(12)

        # ── Behavior + API Keys row ───────────────────────────────────────────
        # Behavior card (left): home for behavior toggles that don't fit the
        # General tab. Staged like all Settings controls — Save commits,
        # anything else discards.
        behavior_frame = QFrame()
        behavior_frame.setObjectName("settingsSection")
        behavior_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        bhv = QVBoxLayout(behavior_frame)
        bhv.setSpacing(8)
        bhv.setContentsMargins(12, 10, 12, 10)
        bhv.addWidget(self._section_label("Behavior"))
        self._smooth_scroll_chk = NAGOCheckBox("Smooth scrolling")
        self._smooth_scroll_chk.setChecked(bool(self.config.get("smooth_scroll", True)))
        self._hover_details_chk = NAGOCheckBox("Card details")
        self._hover_details_chk.setChecked(bool(self.config.get("card_hover_details", True)))
        self._hover_details_chk.setToolTip(tips.HOVER_DETAILS)
        self._smooth_scroll_chk.setToolTip(
            tips.SMOOTH_SCROLL)
        bhv.addWidget(self._smooth_scroll_chk)
        bhv.addStretch()

        # ── API Keys (moved here from General tab) ────────────────────────────
        api_frame = QFrame()
        api_frame.setObjectName("settingsSection")
        api_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        akv = QVBoxLayout(api_frame)
        akv.setSpacing(8)
        akv.setContentsMargins(12, 10, 12, 10)
        akv.addWidget(self._section_label("API Keys"))
        sgdb_row = QHBoxLayout()
        sgdb_lbl = QLabel("SteamGridDB")
        sgdb_lbl.setObjectName("fieldHintSm")
        sgdb_lbl.setFixedWidth(110)
        self.key_input = QLineEdit(self.config.get("sgdb_key", ""))
        self.key_input.setObjectName("dlgInput")
        self.key_input.setPlaceholderText("steamgriddb.com/api")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        sgdb_show = QPushButton("")
        sgdb_show.setIcon(ph_icon("eye", 22))
        sgdb_show.setObjectName("secondary")
        sgdb_show.setFixedWidth(52)
        sgdb_show.setToolTip(tips.SGDB_SHOW)
        sgdb_show.clicked.connect(lambda: self._toggle_key_visibility(self.key_input, sgdb_show))
        sgdb_row.addWidget(sgdb_lbl)
        sgdb_row.addWidget(self.key_input)
        sgdb_row.addWidget(sgdb_show)
        akv.addLayout(sgdb_row)
        _top_row = QHBoxLayout()
        _top_row.setSpacing(12)
        _top_row.addWidget(behavior_frame)
        _top_row.addWidget(api_frame, 1)   # API card takes the remaining width
        advp.addLayout(_top_row)

        # Global env vars
        env_frame = QFrame()
        env_frame.setObjectName("settingsSection")
        env_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        env_frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        ev = QVBoxLayout(env_frame)
        ev.setSpacing(10)
        ev.setContentsMargins(12, 10, 12, 10)
        _genv_title = self._section_label("Global Environment Variables")
        _genv_title.setToolTip(tips.GLOBAL_ENV)
        ev.addWidget(_genv_title)
        self._global_env_grid = QWidget()
        self._global_env_grid.setObjectName("envGrid")
        self._global_env_grid.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._global_env_grid.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        grid_outer = QVBoxLayout(self._global_env_grid)
        grid_outer.setContentsMargins(0, 0, 0, 0)
        grid_outer.setSpacing(0)
        hdr_frame = QFrame()
        hdr_frame.setObjectName("envGridHeader")
        hdr_layout = QHBoxLayout(hdr_frame)
        hdr_layout.setContentsMargins(2, 0, 0, 2)
        hdr_layout.setSpacing(8)
        self._env_hdr_key = QLabel("Variable")
        self._env_hdr_key.setObjectName("envHdrKey")
        self._env_hdr_val = QLabel("Value")
        self._env_hdr_val.setObjectName("envHdrVal")
        hdr_key = self._env_hdr_key
        hdr_val = self._env_hdr_val
        # 13:7 matches _add_env_row's field stretches exactly — the old 3:1
        # put the "Value" header at 75% width while value fields start at 65%,
        # drifting further apart the wider the window.
        hdr_layout.addWidget(hdr_key, 13)
        hdr_layout.addWidget(hdr_val, 7)
        hdr_layout.addSpacing(28)
        grid_outer.addWidget(hdr_frame)
        self._env_rows_widget = QWidget()
        self._env_rows_layout = QVBoxLayout(self._env_rows_widget)
        self._env_rows_layout.setContentsMargins(0, 6, 0, 6)
        self._env_rows_layout.setSpacing(0)
        self._env_rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        # Add variable: a + in the trash buttons' column, on the row right
        # after the last variable (_add_env_row inserts above it). As tall as
        # a variable row (v2_fit_env), so the list stays whole rows.
        self._env_add_row = QWidget()
        _ah = QHBoxLayout(self._env_add_row)
        _ah.setContentsMargins(0, 3, 0, 3)
        _ah.addStretch(1)
        self._env_add_btn = QPushButton()
        self._env_add_btn.setIcon(ph_icon("plus", 22))
        self._env_add_btn.setObjectName("envAddBtn")
        self._env_add_btn.setFixedSize(28, 28)
        self._env_add_btn.setToolTip(tips.ADD_VAR)
        self._env_add_btn.clicked.connect(self._on_env_add)
        _ah.addWidget(self._env_add_btn)
        self._env_rows_layout.addWidget(self._env_add_row)
        env_scroll = QScrollArea()
        env_scroll.setWidgetResizable(True)
        env_scroll.setWidget(self._env_rows_widget)
        env_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        env_scroll.setMinimumHeight(120)
        env_scroll.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        env_scroll.setFrameShape(QFrame.Shape.NoFrame)
        grid_outer.addWidget(env_scroll, 1)
        ev.addWidget(self._global_env_grid, 1)
        saved_pairs = list(parse_env_lines(self.config.get("global_env", "")).items())
        if not saved_pairs:
            saved_pairs = [("", "")]
        for k, v in saved_pairs:
            self._add_env_row(k, v)
        add_row_btn = QPushButton("  Add Variable")
        add_row_btn.setIcon(ph_icon("plus", 22))
        add_row_btn.setObjectName("secondary")
        add_row_btn.clicked.connect(lambda: self._add_env_row("", ""))
        ev.addWidget(add_row_btn, 0, Qt.AlignmentFlag.AlignLeft)
        advp.addWidget(env_frame, 1)

        _add_tab("list", "Advanced", advanced_page)

        # ── TAB 4: Integrations ───────────────────────────────────────────────
        # Home for third-party services NAGO talks to on the user's behalf.
        # ONE card following the Tools-card grammar exactly: rows of
        # [section label fixed 100] + content, split by settingsSep, card
        # padding 12/10 per row rather than on the frame. comet and the GOG
        # account were two separate cards until 05-09; they are one feature
        # (comet cannot run without a GOG token and a token is useless without
        # comet), and two headings for one feature read as two features. comet
        # did not fit the General tab's Tools card because that card sits
        # beside the fixed-height Accent card and a fourth row unbalances the
        # top row.
        integrations_page = QWidget()
        igp = QVBoxLayout(integrations_page)
        igp.setContentsMargins(24, 14, 24, 20)
        igp.setSpacing(12)
        igp.setAlignment(Qt.AlignmentFlag.AlignTop)

        # ── Integrations card: comet binary + GOG account ─────────────────────
        # ONE card following the Tools-card grammar: rows of [section label
        # fixed 100] + content, split by settingsSep. comet and the GOG
        # account were two separate cards until 05-09; they are one feature
        # (comet cannot run without a GOG token and a token is useless without
        # comet), and two headings for one feature read as two features. comet
        # did not fit the General tab's Tools card because that card sits
        # beside the fixed-height Accent card and a fourth row unbalances the
        # top row.
        #
        # LAYOUT: a QGridLayout, not two QHBoxLayouts. The two rows must share
        # a column grid so the player-name field and the GOG code field start
        # at the same x. Fixed-width spacers cannot do that here — the version
        # pill sits between the label and the name field and is elastic by
        # design (70..180: it holds "0.3.2", "Not installed", "checking…" and
        # "0.3.2 → 0.3.3"), so any hand-computed offset drifts the moment the
        # pill's text changes. A grid derives the alignment instead of
        # asserting it.
        #
        #   col:    0        1       2        3        4         5      6     7      8
        #   row 0: comet   pill  install   vsep   Player name  [input ------------->]
        #   row 1: <───────────────────── settingsSep ─────────────────────────────>
        #   row 2: GOG    [status ───────────────────>]        [input] globe check logout
        #
        # Row 0's input spans 5..8 so its right edge finishes with the row; the
        # GOG input occupies col 5 alone, so the two LEFT edges line up, which
        # is the alignment that reads. Row 2's status spans 1..4 for the same
        # reason from the other side.
        intg_frame = QFrame()
        intg_frame.setObjectName("settingsSection")
        intg_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        intg_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        intg_grid = QGridLayout(intg_frame)
        intg_grid.setContentsMargins(12, 10, 12, 10)
        intg_grid.setHorizontalSpacing(10)
        # 10 reproduces the old two-QWidget rhythm exactly: each row carried
        # its own 10px top/bottom padding, so the gap either side of the rule
        # was 10. Keeping it means this change moves the fields into alignment
        # and touches nothing else — the card stays 125px tall.
        intg_grid.setVerticalSpacing(10)
        # Only the input column absorbs slack; everything else keeps its
        # natural width. Without this Qt spreads the extra evenly and the
        # label/pill/button columns drift apart as the window grows.
        intg_grid.setColumnStretch(5, 1)

        _V = Qt.AlignmentFlag.AlignVCenter

        # ── row 0: comet binary + player name ─────────────────────────────────
        _lbl = self._section_label("comet")
        _lbl.setFixedWidth(100)
        _lbl.setToolTip(
            tips.COMET_TOOL)
        intg_grid.addWidget(_lbl, 0, 0, _V)

        self._comet_ver_pill = _pill_lbl(width=110)
        self._comet_ver_pill.setMinimumWidth(70)
        self._comet_ver_pill.setMaximumWidth(180)
        self._comet_ver_pill.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        intg_grid.addWidget(self._comet_ver_pill, 0, 1, _V)

        self._comet_install_btn = QPushButton()
        self._comet_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._comet_install_btn.setObjectName("compatBtn")
        self._comet_install_btn.setFixedWidth(36)
        self._comet_install_btn.setToolTip(tips.install("comet"))
        self._comet_install_btn.clicked.connect(self._on_comet_btn)
        intg_grid.addWidget(self._comet_install_btn, 0, 2, _V)

        # Divides the binary group (name + version + install) from the setting
        # group (player name). Wrapped in a cell widget because a grid cell
        # cannot carry the 4px breathing space on either side of the rule the
        # way addSpacing() did in the old box layout.
        _vsep_cell = QWidget()
        _vsep_cell.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        _vsep_box = QHBoxLayout(_vsep_cell)
        _vsep_box.setContentsMargins(4, 0, 4, 0)
        _vsep_box.setSpacing(0)
        _vsep_box.addWidget(_vsep())
        intg_grid.addWidget(_vsep_cell, 0, 3, _V)

        # Player name shares this row rather than sitting on one of its own —
        # the binary row had a wide empty gap between the label and the pill.
        # This is comet's --username argument, NOT a GOG account field: comet
        # passes the string straight to the game's SDK as user_name
        # (communication_service.rs:235) with no validation, no lookup, and no
        # comparison against the account the tokens belong to. Staged like
        # every other Settings field.
        _name_lbl = QLabel("Player name")
        _name_lbl.setObjectName("fieldHintSm")
        _name_lbl.setFixedWidth(80)
        intg_grid.addWidget(_name_lbl, 0, 4, _V)

        self.comet_username_input = QLineEdit(self.config.get("comet_username", ""))
        self.comet_username_input.setObjectName("dlgInput")
        self.comet_username_input.setPlaceholderText("required by comet")
        self.comet_username_input.setToolTip(
            tips.COMET_USER)
        intg_grid.addWidget(self.comet_username_input, 0, 5, 1, 4, _V)

        # ── divider ───────────────────────────────────────────────────────────
        _intg_sep = _HairLine()
        _intg_sep.setFrameShape(QFrame.Shape.HLine)
        _intg_sep.setObjectName("settingsSep")
        _intg_sep.setFixedHeight(1)
        intg_grid.addWidget(_intg_sep, 1, 0, 1, 9)

        # ── row 2: GOG account ────────────────────────────────────────────────
        # ONE row carrying both states, not the two rows this was until 05-09.
        # _refresh_gog_login_state already drove visibility per state, so the
        # sign-in widgets and the logout button were never on screen together
        # — the second row existed only to hold the status text.
        #
        # NOTE: login/logout are IMMEDIATE actions, not staged — they perform a
        # network exchange and write COMET_CREDS on the spot. Save does not
        # commit them and Cancel does not undo them. The player name above IS
        # staged. Deliberate: staging a token exchange would mean holding a
        # live credential in memory until Save, and the authorization code
        # expires in about two minutes.
        _gog_lbl = self._section_label("GOG")
        _gog_lbl.setFixedWidth(100)
        _gog_lbl.setToolTip(
            tips.GOG_SIGNIN)
        intg_grid.addWidget(_gog_lbl, 2, 0, _V)

        # Status text. wordWrap is OFF: in a single row a wrapping label grows
        # the row's height instead of its width, which would make the card jump
        # every time the text changed. _ElidedLabel adds an ellipsis rather
        # than clipping mid-word, and _gog_status() mirrors the untruncated
        # wording into the tooltip, so nothing is lost at any dialog width.
        self._gog_status_lbl = _ElidedLabel()
        self._gog_status_lbl.setObjectName("settingsMuted")
        self._gog_status_lbl.setWordWrap(False)
        self._gog_status_lbl.setMinimumWidth(0)
        intg_grid.addWidget(self._gog_status_lbl, 2, 1, 1, 4, _V)

        self._gog_code_input = QLineEdit()
        self._gog_code_input.setObjectName("dlgInput")
        self._gog_code_input.setPlaceholderText(
            "paste the address bar from the page that opens")
        self._gog_code_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._gog_code_input.setMinimumWidth(220)
        self._gog_code_input.returnPressed.connect(self._on_gog_submit_code)
        intg_grid.addWidget(self._gog_code_input, 2, 5, _V)

        self._gog_open_btn = QPushButton("")
        self._gog_open_btn.setIcon(ph_icon("globe", 22))
        self._gog_open_btn.setObjectName("secondary")
        self._gog_open_btn.setFixedWidth(52)
        self._gog_open_btn.setToolTip(
            tips.GOG_OPEN)
        self._gog_open_btn.clicked.connect(self._on_gog_open_login)
        intg_grid.addWidget(self._gog_open_btn, 2, 6, _V)

        self._gog_submit_btn = QPushButton("")
        self._gog_submit_btn.setIcon(ph_icon("check", 22))
        self._gog_submit_btn.setObjectName("secondary")
        self._gog_submit_btn.setFixedWidth(52)
        self._gog_submit_btn.setToolTip(tips.GOG_SUBMIT)
        self._gog_submit_btn.clicked.connect(self._on_gog_submit_code)
        intg_grid.addWidget(self._gog_submit_btn, 2, 7, _V)

        self._gog_logout_btn = QPushButton("")
        self._gog_logout_btn.setIcon(ph_icon("x-circle", 22))
        self._gog_logout_btn.setObjectName("secondary")
        self._gog_logout_btn.setFixedWidth(52)
        self._gog_logout_btn.setToolTip(tips.GOG_LOGOUT)
        self._gog_logout_btn.clicked.connect(self._on_gog_logout)
        intg_grid.addWidget(self._gog_logout_btn, 2, 8, _V)

        igp.addWidget(intg_frame)

        # ── NW.js card ────────────────────────────────────────────────────────
        # A SECOND card, not a row in the comet grid above. That grid pins its
        # columns so the player-name and GOG-code inputs share a left edge, and
        # its middle column is an elastic pill — adding an unrelated row would
        # either have to fit that column structure or disturb it. The page is a
        # QVBoxLayout, so a separate frame appends below and touches nothing.
        #
        # Path only, no bundled download: version selection, extraction and
        # update handling are what turn this into a large feature, and the
        # runtime is a single tarball from nwjs.io. NAGO checks the file is
        # there and executable; it does not run it to read a version, which
        # would put a subprocess on the settings-open path.
        nwjs_frame = QFrame()
        nwjs_frame.setObjectName("settingsSection")
        nwjs_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        nwjs_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        _nwv = QVBoxLayout(nwjs_frame)
        _nwv.setSpacing(6)
        _nwv.setContentsMargins(12, 10, 12, 10)

        _nw_hdr = QHBoxLayout()
        _nw_lbl = self._section_label("NW.js Runtime")
        _nw_lbl.setToolTip(
            tips.NWJS_RUNTIME)
        _nw_hdr.addWidget(_nw_lbl)
        _nw_hdr.addStretch()
        # settingsPill, not fieldHint: this is a state readout (is the runtime
        # usable or not), and the qss already themes ok/error/pending for both
        # light and dark. A plain grey hint made "File not found" look the same
        # as "Ready" at a glance.
        self._nwjs_hint = QLabel("")
        self._nwjs_hint.setObjectName("settingsPill")
        _nw_hdr.addWidget(self._nwjs_hint)
        _nwv.addLayout(_nw_hdr)

        # The extracted NW.js folder holds ~40 files and the one that matters
        # has no extension, so "browse to NW.js" is not self-explanatory.
        _nw_help = QLabel("Select the file named \u201cnw\u201d (no extension) inside the "
                          "extracted NW.js folder \u2014 not nw.exe, not the folder itself.")
        _nw_help.setObjectName("fieldHint")
        _nw_help.setWordWrap(True)
        _nwv.addWidget(_nw_help)

        _nw_row = QHBoxLayout()
        _nw_row.setSpacing(6)
        self.nwjs_path_input = QLineEdit(self.config.get("nwjs_path", ""))
        self.nwjs_path_input.setObjectName("dlgInput")
        self.nwjs_path_input.setPlaceholderText("/path/to/nwjs/nw")
        self.nwjs_path_input.textChanged.connect(self._refresh_nwjs_hint)
        _nw_row.addWidget(self.nwjs_path_input)
        _nw_browse = QPushButton("Browse")
        _nw_browse.setObjectName("secondary")
        _nw_browse.setFixedWidth(80)
        _nw_browse.clicked.connect(self._browse_nwjs_path)
        _nw_row.addWidget(_nw_browse)
        _nw_clear = QPushButton("Reset")
        _nw_clear.setObjectName("secondary")
        _nw_clear.setFixedWidth(80)
        _nw_clear.clicked.connect(lambda: self.nwjs_path_input.setText(""))
        _nw_row.addWidget(_nw_clear)
        _nwv.addLayout(_nw_row)

        igp.addWidget(nwjs_frame)
        self._refresh_nwjs_hint()

        _add_tab("globe", "Integrations", integrations_page)

        tab_bar_layout.addStretch()

        # ── Save footer ───────────────────────────────────────────────────────
        save_row = QHBoxLayout()
        save_row.setContentsMargins(0, 18, 0, 0)
        save_row.setSpacing(24)
        save_row.addStretch()
        save_btn = QPushButton("  Save Settings")
        save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        save_btn.setObjectName("primary")
        save_btn.setFixedWidth(160)
        save_btn.clicked.connect(self._save)
        save_row.addWidget(save_btn)
        outer.addLayout(save_row)

        # Wire panel's tab button list for paintEvent erase calculation
        self._panel._tab_btns = self._tab_btns

        # Activate first tab
        self._switch_tab(0)

        self._refresh_umu_status()
        self._refresh_winetricks_status()
        self._refresh_ludusavi_status()
        self._refresh_comet_status()
        # OptiScaler: built here, not in the old card grid — it only ever
        # appears in the v2 Tools list (_build_v2 re-parents it there).
        self._opti_ver_pill = _pill_lbl(width=110)
        self._opti_install_btn = QPushButton()
        self._opti_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._opti_install_btn.setToolTip(tips.install("OptiScaler"))
        self._opti_install_btn.clicked.connect(self._on_opti_btn)
        # Who runs OptiScaler. Saved with Save (Cancel leaves it as it was).
        self._opti_mgr_combo = NAGOComboBox()
        self._opti_mgr_combo.setObjectName("dlgCombo")
        self._opti_mgr_combo.addItem("By NAGO", userData="nago")
        self._opti_mgr_combo.addItem("By Proton", userData="proton")
        self._set_opti_manager(self.config)
        self._opti_mgr_combo.setFixedWidth(130)
        self._opti_mgr_combo.setToolTip(
            tips.OPTI_MANAGER)
        self._refresh_opti_status()
        self._patcher_ver_pill = _pill_lbl(width=110)
        self._patcher_install_btn = QPushButton()
        self._patcher_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._patcher_install_btn.clicked.connect(lambda: self._xt_btn("patcher"))
        self._xt_refresh("patcher")
        self._asi_ver_pill = _pill_lbl(width=110)
        self._asi_install_btn = QPushButton()
        self._asi_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._asi_install_btn.clicked.connect(lambda: self._xt_btn("asi"))
        self._xt_refresh("asi")
        self._build_v2()

    # ══ Settings v2: the controls above, re-laid into the Edit-style frame ══
    # Every control is still the one _build made — same objects, same signals,
    # same revert()/_save() — only its parent changes. The old tab panel stays
    # alive (hidden) because a few stubs that revert/_save touch still live in
    # it; deleting it would delete them.
    _V2_TABS = (("gen",   "palette",        "General"),
                ("wine",  "cpu",            "Wine && Proton"),
                ("tools", "package",        "Tools"))
    # (Accounts tab retired: the SteamGridDB key is under General › Cover art,
    # the GOG sign-in under Tools › comet — the only thing that uses it.)

    def _build_v2(self):
        _take = GameDialog._v2_take
        # Inline styles that bake a theme colour re-run from here on a live
        # theme switch (v2_restyle) — the page outlives the switch.
        self._v2_restylers = []
        outer = self.layout()
        # Old frame out: tab panel and the Save Settings row.
        while outer.count():
            it = outer.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
            elif it.layout() is not None:
                lay = it.layout()
                for i in range(lay.count()):
                    _w = lay.itemAt(i).widget()
                    if _w is not None:
                        _w.hide()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        def _sub(text):
            l = QLabel(text.upper())
            l.setObjectName("sectionLabel")
            return l

        def _sep():
            f = _HairLine()
            f.setFrameShape(QFrame.Shape.HLine)
            f.setObjectName("dialogSepFlush")
            f.setFixedHeight(1)
            return f

        def _rowlbl(text, w=104):
            l = QLabel(text)
            l.setFixedWidth(w)

            def _st(l=l):
                l.setStyleSheet(f"font-size: 14px; color: {_t('#e4e4e7', '#27272a')};"
                                " background: transparent;")
            _st()
            self._v2_restylers.append(_st)
            return l

        def _row(label, *widgets):
            box = QWidget()
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8)
            if label:
                h.addWidget(_rowlbl(label))
            for i, w in enumerate(widgets):
                if w is None:
                    h.addStretch(1)
                elif isinstance(w, QLayout):
                    h.addLayout(w, 1)
                else:
                    h.addWidget(_take(w))
            return box

        def _head(left, right=None):
            box = QWidget()
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8)
            h.addWidget(left)
            h.addStretch(1)
            if right is not None:
                h.addWidget(_take(right), 0, Qt.AlignmentFlag.AlignVCenter)
            return box

        def _btn(text, slot=None, icon=None, primary=False):
            b = QPushButton(f"  {text}" if icon else text)
            b.setObjectName("primary" if primary else "secondary")
            if icon:
                b.setIcon(ph_icon(icon, 18, "#ffffff" if primary else None))
            _tight_btn(b, 32)
            if slot is not None:
                b.clicked.connect(slot)
            return b

        def _page():
            pg = QWidget()
            v = QVBoxLayout(pg)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(12)
            return pg, v

        # ── Section bar + one pane ───────────────────────────────────────────
        self._v2_bar, nv = _v2_segbar()
        pane = QFrame()
        pane.setObjectName("settingsSection")
        pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pv = QVBoxLayout(pane)
        pv.setContentsMargins(12, 10, 12, 10)
        pv.setSpacing(0)
        self._v2_stack = QStackedWidget()
        pv.addWidget(self._v2_stack)
        outer.addWidget(self._v2_bar, 0)
        outer.addWidget(pane, 1)
        self._v2_nav, self._v2_pages = {}, {}
        self._v2_cur = ""

        def _add(key, icon, label, page):
            item = _SegTab(icon, label)
            item.clicked.connect(lambda _=False, k=key: self._v2_go(k))
            nv.addWidget(item, 1)
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            sa.setObjectName("v2Scroll")
            page.setObjectName("v2Page")
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            page.layout().setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
            sa.setWidget(page)
            sa.setStyleSheet(
                "QScrollArea#v2Scroll, QWidget#qt_scrollarea_viewport,"
                " QWidget#v2Page { background: transparent; border: none; }")
            self._v2_stack.addWidget(sa)
            self._v2_nav[key] = item
            self._v2_pages[key] = sa

        # ── General ──────────────────────────────────────────────────────────
        pg, v = _page()
        v.addWidget(_sub("Appearance"))
        # Theme: a two-segment switch over the existing checkbox, which stays
        # the value _save/revert read. Its toggled signal keeps the segments
        # honest when revert() resets it.
        self._theme_bar, _tb = _v2_segbar()
        self._theme_bar.setFixedWidth(200)
        self._theme_dark = QPushButton("Dark")
        self._theme_light = QPushButton("Light")
        for _b, _light in ((self._theme_dark, False), (self._theme_light, True)):
            _b.setCheckable(True)
            _b.setFixedHeight(28)
            _b.setCursor(Qt.CursorShape.PointingHandCursor)
            _tb.addWidget(_b, 1)

        def _sync_theme(_=None):
            lt = self._light_theme_chk.isChecked()
            self._theme_dark.setChecked(not lt)
            self._theme_light.setChecked(lt)

        def _pick_theme(light):
            # A checkable QPushButton un-checks itself when clicked while
            # already on; re-sync after setting the value so the active
            # segment always reads as active.
            self._light_theme_chk.setChecked(light)
            _sync_theme()
        self._theme_dark.clicked.connect(lambda _=False: _pick_theme(False))
        self._theme_light.clicked.connect(lambda _=False: _pick_theme(True))
        self._light_theme_chk.toggled.connect(_sync_theme)
        _sync_theme()
        seg_radios((self._theme_dark, self._theme_light))
        _take(self._light_theme_chk).hide()
        v.addWidget(_row("Theme", self._theme_bar, None))

        _sw = QHBoxLayout()
        _sw.setSpacing(6)
        for _hex, _sb in self._accent_btns:
            _take(_sb)
            _sw.addWidget(_sb)
        _sw.addStretch(1)
        v.addWidget(_row("Accent", _sw))

        _cs = QHBoxLayout()
        _cs.setSpacing(10)
        _cs.addWidget(_take(self._card_size_slider), 1)
        _cs.addWidget(_take(self._card_size_val))
        v.addWidget(_row("Card size", _cs))
        v.addWidget(_sep())

        v.addWidget(_sub("Library"))
        self._show_play_btn_chk.setSwitch("", label="Play button")
        self._show_rating_chk.setSwitch("", label="Rating")
        self._smooth_scroll_chk.setSwitch("", label="Smooth scroll")
        _g1 = QHBoxLayout()
        _g1.setSpacing(12)
        for _c in (self._show_play_btn_chk, self._show_rating_chk, self._hover_details_chk):
            _g1.addWidget(_take(_c), 1)
        v.addLayout(_g1)
        # Second row on the same three columns (empty slots keep it aligned
        # with the row above).
        self._hover_details_chk.setSwitch("", label="Card details")
        _g1b = QHBoxLayout()
        _g1b.setSpacing(12)
        _g1b.addWidget(_take(self._smooth_scroll_chk), 1)
        _g1b.addWidget(QWidget(), 1)
        _g1b.addWidget(QWidget(), 1)
        v.addLayout(_g1b)
        v.addWidget(_sep())

        v.addWidget(_sub("System tray"))
        self._tray_on_game_run.setSwitch("", label="Hide on launch")
        self._tray_on_close.setSwitch("", label="Close to tray")
        self._tray_show_on_exit.setSwitch("", label="Restore on exit")
        _g2 = QHBoxLayout()
        _g2.setSpacing(12)
        _g2.addWidget(_take(self._tray_on_game_run), 1)
        _g2.addWidget(_take(self._tray_show_on_exit), 1)
        _g2.addWidget(_take(self._tray_on_close), 1)
        v.addLayout(_g2)
        v.addWidget(_sep())

        # Cover art: the SteamGridDB key (art is all it's for).
        v.addWidget(_sub("Cover art"))
        self._sgdb_show_btn = _btn("Show")

        def _toggle_sgdb():
            hide = self.key_input.echoMode() == QLineEdit.EchoMode.Normal
            self.key_input.setEchoMode(QLineEdit.EchoMode.Password if hide
                                       else QLineEdit.EchoMode.Normal)
            self._sgdb_show_btn.setText("Show" if hide else "Hide")
        self._sgdb_show_btn.clicked.connect(_toggle_sgdb)
        _getkey = _btn("Get a key", lambda: QDesktopServices.openUrl(
            QUrl("https://www.steamgriddb.com/profile/preferences/api")))
        self.key_input.setPlaceholderText("SteamGridDB API key")
        v.addWidget(_row("SteamGridDB", self.key_input, self._sgdb_show_btn, _getkey))
        _sg_hint = QLabel("Covers, heroes and icons in Change art")
        _sg_hint.setObjectName("fieldHint")
        v.addWidget(_sg_hint)
        v.addStretch(1)
        _add("gen", *self._V2_TABS[0][1:], pg)

        # ── Wine & Proton ────────────────────────────────────────────────────
        pg, v = _page()
        v.addWidget(_head(_sub("Default Proton")))      # build count: in the dropdown
        v.addWidget(_take(self.proton_selector))
        v.addWidget(_sep())
        v.addWidget(_head(_sub("Wine prefixes")))      # the empty field shows the default path
        v.addWidget(_row(None, self.prefix_path_input,
                         _btn("Browse…", self._browse_prefix_path)))
        v.addWidget(_sep())
        # Shader cache | Program scaling, side by side: one row instead of two
        # sections, so the environment variables list keeps its height. The
        # hint lines live in the tooltips.
        self._pg_shader_cache_chk.setSwitch("", label="Per game")
        self._pg_shader_cache_chk.setToolTip(tips.SHADER_CACHE_PER_GAME)
        _pair = QWidget()
        _ph = QHBoxLayout(_pair)
        _ph.setContentsMargins(0, 0, 0, 0)
        _ph.setSpacing(16)
        for _title, _w in (("Shader cache", self._pg_shader_cache_chk),
                           ("Program scaling", self._scale_combo)):
            _col = QWidget()
            _cv = QVBoxLayout(_col)
            _cv.setContentsMargins(0, 0, 0, 0)
            _cv.setSpacing(12)
            _cv.addWidget(_sub(_title))
            _cv.addWidget(_take(_w), 0, Qt.AlignmentFlag.AlignLeft)
            _ph.addWidget(_col, 1)
        v.addWidget(_pair)
        v.addWidget(_sep())
        v.addWidget(_head(_sub("Environment variables")))
        v.addWidget(_take(self._global_env_grid))
        self._v2_env_scroll = self._global_env_grid.findChild(QScrollArea)
        # Let the grid's own card-coloured background (QWidget#envGrid) show
        # through the list. The scroll area's viewport otherwise paints the
        # window colour, which is within a shade of the fields' fill — the
        # fields all but vanished into it.
        if self._v2_env_scroll is not None:
            # Selectors, not bare "background:" — a bare declaration cascades
            # to every child and would strip the fields' own fill too.
            # Opaque, in the section card's own colour (SECTION_BG), not
            # transparent: a scroll area blits its viewport when it scrolls and
            # repaints only the strip that scrolled in. With a see-through
            # viewport the blit drags stale pixels along, and a removed row's
            # text could linger as a ghost between the live rows.
            self._env_rows_widget.setObjectName("envRows")

            def _st_env(sc=self._v2_env_scroll):
                bg = _t("#222227", "#ececf1")
                sc.setStyleSheet(
                    "QScrollArea { background: transparent; border: none; }"
                    f"QWidget#qt_scrollarea_viewport {{ background: {bg}; }}"
                    f"QWidget#envRows {{ background: {bg}; }}")
            _st_env()
            self._v2_restylers.append(_st_env)
            # The list's scrollbar lives in the section's right padding, not
            # inside the list: there it took 6 px off every row and sat
            # tight against the trash buttons. The real scrollbar stays off;
            # this one mirrors it and is placed by hand (_place_env_sb).
            _src = self._v2_env_scroll.verticalScrollBar()
            self._v2_env_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            _ext = QScrollBar(Qt.Orientation.Vertical, pane)
            _ext.hide()
            self._env_ext_sb = _ext
            _src.rangeChanged.connect(lambda lo, hi: (_ext.setRange(lo, hi), self._place_env_sb()))
            _src.valueChanged.connect(_ext.setValue)
            _ext.valueChanged.connect(_src.setValue)
            self._env_sb_pane = pane
            for _w in (self._v2_env_scroll, pane):
                _w.installEventFilter(self)
        v.addStretch(1)
        _add("wine", *self._V2_TABS[1][1:], pg)

        # ── Tools ────────────────────────────────────────────────────────────
        pg, v = _page()

        def _tip_to_text(btn, mapper):
            # The role setters (_set_umu_btn_role and friends) describe the
            # action in the tooltip. Mirror that into a short label so the
            # buttons say what they do instead of being two look-alike icons.
            _orig = btn.setToolTip

            def _set(tip, _o=_orig, _b=btn, _m=mapper):
                _o(tip)
                _b.setText(_m(tip or ""))
            btn.setToolTip = _set
            btn.setObjectName("secondary")
            btn.setMinimumWidth(0)
            btn.setMaximumWidth(16777215)
            _tight_btn(btn, 32)
            btn.setIconSize(QSize(16, 16))
            _set(btn.toolTip())

        def _act_label(tip):
            t = tip.strip()
            if t.startswith("Check"):
                return "  Check"
            if t.startswith("Install update"):
                return "  Update"          # tooltip keeps the full "Install update"
            return "  " + (t.split()[0] if t else "Install")

        for _b in (self._umu_install_btn, self._wt_install_btn,
                   self._lud_install_btn, self._comet_install_btn,
                   self._opti_install_btn, self._patcher_install_btn,
                   self._asi_install_btn):
            _tip_to_text(_b, _act_label)

        # A Phosphor symbol per tool, plain, in the normal icon colour.
        _TILE_ICON = {"u": "rocket-launch", "W": "wine", "L": "floppy-disk",
                      "nw": "hexagon", "c": "shooting-star", "o": "sparkle",
                      "p": "flask", "a": "stack"}   # atom = Proton (Rescan)

        def _tool_row(letter, name, desc, pill, *btns):
            box = QWidget()
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 2, 0, 2)
            h.setSpacing(12)
            tile = QLabel()
            tile.setFixedSize(36, 36)
            tile.setAlignment(Qt.AlignmentFlag.AlignCenter)

            # The 36 px box keeps names and descriptions on one column.
            def _st_tile(t=tile, ic=_TILE_ICON[letter]):
                t.setStyleSheet("background: transparent;")
                t.setPixmap(ph_icon(ic, 22).pixmap(22, 22))
            _st_tile()
            self._v2_restylers.append(_st_tile)
            h.addWidget(tile, 0, Qt.AlignmentFlag.AlignVCenter)
            col = QVBoxLayout()
            col.setSpacing(1)
            n = QLabel(name)

            def _st_name(n=n):
                n.setStyleSheet(f"font-size: 14px; font-weight: 600;"
                                f" color: {_t('#f4f4f5', '#18181b')}; background: transparent;")
            _st_name()
            self._v2_restylers.append(_st_name)
            d = QLabel(desc)
            d.setObjectName("fieldHint")
            col.addWidget(n)
            col.addWidget(d)
            d.setVisible(bool(d.text()))
            h.addLayout(col, 1)
            _take(pill)
            pill.setMinimumWidth(0)
            pill.setMaximumWidth(260)
            pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            # Plain muted text, like NAGO's other labels — not a coloured
            # pill. A name other than settingsPill keeps the pill QSS off it;
            # _set_pill still sets its text (its pillState then styles nothing).
            pill.setObjectName("toolStatus")
            pill.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            def _st_status(p_=pill):
                p_.setStyleSheet(f"color: {_t('#8a8a93', '#71717a')}; background: transparent;"
                                 " font-size: 13px; padding: 0;")
            _st_status()
            self._v2_restylers.append(_st_status)
            pill.show()
            h.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
            for b in btns:
                h.addWidget(_take(b), 0, Qt.AlignmentFlag.AlignVCenter)
            return box

        v.addWidget(_tool_row("u", "umu-launcher", "Runs every Windows game",
                              self._umu_ver_pill, self._umu_install_btn))
        v.addWidget(_sep())
        v.addWidget(_tool_row("W", "Winetricks", "Runtimes and fonts for prefixes",
                              self._wt_ver_pill, self._wt_install_btn))
        v.addWidget(_sep())
        # No "Update database" button: Check refreshes the database too, and
        # backups refresh it themselves once a week (backup_engine._ensure_manifest).
        v.addWidget(_tool_row("L", "Ludusavi", "Save backups",
                              self._lud_ver_pill, self._lud_install_btn))
        v.addWidget(_sep())
        # Turned on per game (Edit → Display). NAGO puts it next to the game's
        # exe while it runs, so store launchers never load it.
        _opti_row = _tool_row("o", "OptiScaler", "Swap DLSS, FSR, XeSS",
                              self._opti_ver_pill, self._opti_mgr_combo,
                              self._opti_install_btn)
        _opti_row.setToolTip(tips.OPTI_TOOL)
        v.addWidget(_opti_row)
        # Its own row: a rolling build that game updates can break, so it is
        # updated on its own, without touching OptiScaler. No separator above:
        # it belongs with OptiScaler.
        _pat_row = _tool_row("p", "OptiPatcher", "OptiScaler plugin: DLSS inputs without spoofing",
                             self._patcher_ver_pill, self._patcher_install_btn)
        _pat_row.setToolTip(tips.PATCHER_TOOL)
        v.addWidget(_pat_row)
        # Its own project and release (ThirteenAG's), so its own row: only
        # needed when a game loads OptiScaler through an ASI loader.
        _asi_row = _tool_row("a", "Ultimate ASI Loader", "Loads OptiScaler.asi in ASI mode",
                             self._asi_ver_pill, self._asi_install_btn)
        _asi_row.setToolTip(tips.ASI_TOOL)
        v.addWidget(_asi_row)
        v.addWidget(_sep())
        # NW.js: Browse + clear only. The path field stays the value revert()
        # and _save read; it is just not shown — the pill reports the result
        # and the row's tooltip carries the full path.
        _take(self.nwjs_path_input).hide()
        self._nw_browse_btn = _btn("Browse…", self._browse_nwjs_path)
        # No clear (✕): NW.js is opted into per game (Edit), and a missing
        # runtime falls back to Proton at launch, so wiping the path is never
        # needed.
        self._nw_row = _tool_row("nw", "NW.js", "RPG Maker MV/MZ without Proton",
                                 self._nwjs_hint, self._nw_browse_btn)
        v.addWidget(self._nw_row)

        def _sync_nw(_=None):
            p = self.nwjs_path_input.text().strip()
            self._nw_row.setToolTip(p or tips.NWJS_PICK)
        self.nwjs_path_input.textChanged.connect(_sync_nw)
        _sync_nw()
        v.addWidget(_sep())
        v.addWidget(_tool_row("c", "comet", "GOG achievements, friends, lobbies",
                              self._comet_ver_pill, self._comet_install_btn))
        # comet's own settings, indented under it: the GOG sign-in (nothing
        # else in NAGO uses the account) and the multiplayer name. Greyed out
        # until comet is installed — see _sync_gog_block.
        self._gog_block = QWidget()
        _gbv = QVBoxLayout(self._gog_block)
        _gbv.setContentsMargins(48, 2, 0, 0)     # 36 tile + 12 gap: under the name
        _gbv.setSpacing(8)
        # No "GOG account" status row: signed in, the Player name row and its
        # Sign out button already say so; signed out, the sign-in row does.
        # Sign-in progress and errors go to the note line under the block
        # (_gog_status), which freed the row the ASI loader took.
        self._gog_open_btn.setText("  Sign in on gog.com")
        self._gog_open_btn.setIcon(ph_icon("globe", 18))
        self._gog_submit_btn.setText("Sign in")
        self._gog_submit_btn.setIcon(QIcon())
        self._gog_logout_btn.setText("  Sign out")
        self._gog_logout_btn.setIcon(ph_icon("sign-out", 18))
        for _b in (self._gog_open_btn, self._gog_submit_btn, self._gog_logout_btn):
            _b.setMinimumWidth(0)
            _b.setMaximumWidth(16777215)
            _tight_btn(_b, 32)
        self._gog_code_input.setMinimumWidth(0)
        self._gog_code_input.setSizePolicy(QSizePolicy.Policy.Expanding,
                                           QSizePolicy.Policy.Fixed)
        self._gog_code_input.setPlaceholderText("…then paste the address bar here")
        # The sign-in row (button, code field, Sign in) shows only while
        # signed out; Sign out sits at the end of the Player name row, so a
        # signed-in account costs no extra line (_refresh_gog_login_state).
        self._gog_signin_row = _row(None, self._gog_open_btn, self._gog_code_input,
                                    self._gog_submit_btn)
        self._gog_signin_row.layout().setAlignment(Qt.AlignmentFlag.AlignLeft)
        _gbv.addWidget(self._gog_signin_row)
        self._gog_logout_btn.setSizePolicy(QSizePolicy.Policy.Maximum,
                                           QSizePolicy.Policy.Fixed)
        self.comet_username_input.setPlaceholderText("Your name in multiplayer")
        _gbv.addWidget(_row("Player name", self.comet_username_input, self._gog_logout_btn))
        self._gog_note = QLabel("")
        self._gog_note.setObjectName("fieldHint")
        self._gog_note.setWordWrap(True)
        _gbv.addWidget(self._gog_note)
        v.addWidget(self._gog_block)
        # The comet refresh ran before this block existed (it returned early),
        # so the note started empty; fill it now.
        self._sync_gog_block(bool(get_comet_version()))
        # One width for every button in the column — measured from the widest
        # label any of them can show (Sign out) — so their edges, and the
        # status text beside them, line up whatever each one says.
        # Each button measured only with the labels it can actually show.
        _tool_lbls = ("  Install", "  Check", "  Update", "  Fetch")
        _col_btns = ((self._umu_install_btn, _tool_lbls), (self._wt_install_btn, _tool_lbls),
                     (self._lud_install_btn, _tool_lbls), (self._comet_install_btn, _tool_lbls),
                     (self._opti_install_btn, _tool_lbls),
                     (self._patcher_install_btn, _tool_lbls),
                     (self._asi_install_btn, _tool_lbls),
                     (self._nw_browse_btn, ("Browse\u2026",)),
                     (self._gog_logout_btn, ("  Sign out",)))
        _w = 0
        for _b, _lbls in _col_btns:
            _was = _b.text()
            for _l in _lbls:
                QPushButton.setText(_b, _l)
                _w = max(_w, _b.sizeHint().width())
            QPushButton.setText(_b, _was)
        for _b, _lbls in _col_btns:
            _b.setFixedWidth(_w)
        v.addStretch(1)
        _add("tools", *self._V2_TABS[2][1:], pg)


        # ── Footer ───────────────────────────────────────────────────────────
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 2, 0, 0)
        foot.setSpacing(14)
        foot.addStretch(1)
        self.v2_cancel_btn = QPushButton("  Cancel")
        self.v2_cancel_btn.setIcon(ph_icon("x", 22))
        self.v2_cancel_btn.setObjectName("secondary")
        foot.addWidget(self.v2_cancel_btn)
        self.v2_save_btn = QPushButton("  Save")
        self.v2_save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        self.v2_save_btn.setObjectName("primary")
        self.v2_save_btn.setMinimumWidth(120)
        foot.addWidget(self.v2_save_btn)
        outer.addLayout(foot)
        self._v2_go("gen")

    ENV_ROWS_VISIBLE = 4

    def v2_fit_env(self, rows: int | None = None) -> int:
        """Size the env list to show exactly `rows` (default ENV_ROWS_VISIBLE) whole rows —
        never a half row cut by the box edge. Measured from a real row (or a
        styled probe field when the list is empty), so it holds at any font
        or scale; call once the page is polished."""
        sc = getattr(self, "_v2_env_scroll", None)
        if sc is None:
            return 0
        rows = rows or self.ENV_ROWS_VISIBLE
        row = None
        for i in range(self._env_rows_layout.count()):
            row = self._env_rows_layout.itemAt(i).widget()
            if row is not None and row is not getattr(self, "_env_add_row", None):
                break
            row = None
        if row is not None:
            pitch = row.sizeHint().height()
        else:
            probe = QLineEdit()
            probe.setObjectName("dlgInputMono")
            probe.ensurePolished()
            pitch = max(probe.sizeHint().height(), 28) + 6   # row margins 3+3
            probe.deleteLater()
        # The 6 px breathing room above and below the rows lives OUTSIDE the
        # scrolled content (viewport margins), not inside it. Inside, the
        # content was "margin + k rows + margin" while the view was N rows
        # plus some margin — the two could never both be whole rows, so either
        # exactly-N showed a scrollbar or the top of row N+1 peeked in. Now the
        # view is exactly N rows and the content exactly k rows: no scrollbar
        # at k == N, and both ends of the scroll land on row edges.
        if not getattr(self, "_env_vp_margins_moved", False):
            m = self._env_rows_layout.contentsMargins()
            self._env_vp_pad = (m.top(), m.bottom())
            self._env_rows_layout.setContentsMargins(m.left(), 0, m.right(), 0)
            sc.setViewportMargins(0, m.top(), 0, m.bottom())
            self._env_vp_margins_moved = True
        top, bot = self._env_vp_pad
        sc.setFixedHeight(top + bot + pitch * rows + sc.frameWidth() * 2)
        sc.verticalScrollBar().setSingleStep(pitch)
        if getattr(self, "_env_add_row", None) is not None:
            self._env_add_row.setFixedHeight(pitch)
        # Qt only re-measures layouts of visible widgets. When Wine & Proton
        # isn't the current tab (Settings opens on General), its page keeps a
        # cached sizeHint from whatever height the list had last time it was
        # shown — the dialog then gets sized from a stale number and the tab
        # scrolls. Drop the cached hints up the chain so the measurement is live.
        w = sc.parentWidget()
        while w is not None:
            w.updateGeometry()
            if w.layout() is not None:
                w.layout().invalidate()
            if w is self:
                break
            w = w.parentWidget()
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest.value)
        return pitch


    def _v2_go(self, key: str):
        if key not in self._v2_pages:
            return
        if self._v2_cur == "tools" and key != "tools":
            # The clipboard watcher must never outlive the tab that armed it.
            try:
                self._disarm_gog_clipboard()
            except Exception:
                pass
        self._v2_cur = key
        self._v2_stack.setCurrentWidget(self._v2_pages[key])
        for k, item in self._v2_nav.items():
            item.setActive(k == key)

    def v2_restyle(self):
        """Re-derive the theme/accent-baked colours (section bars, tab icons)
        — the page outlives a theme or accent change, the dialog does not."""
        try:
            _v2_segbar_restyle(self._v2_bar)
            _v2_segbar_restyle(self._theme_bar)
            seg_radios_restyle((self._theme_dark, self._theme_light))
            for item in self._v2_nav.values():
                item._repaint_icon()
            for f in self._v2_restylers:
                f()
            self._update_card_size_label(self._card_size_slider.value())
        except (AttributeError, RuntimeError):
            pass

    def hideEvent(self, event):
        """Stop the clipboard watcher whenever this page stops being shown.

        Covers every exit: navigating to another sidebar page, the window
        closing, and the app quitting. The watcher reads the clipboard, so it
        must never outlive the page that armed it — leaving it running would
        mean NAGO watching the clipboard from a screen the user has left.
        Saving disarms too (see _save).
        """
        try:
            self._disarm_gog_clipboard()
        except Exception:
            pass
        super().hideEvent(event)

    def _switch_tab(self, idx: int):
        """Activate tab at idx, update button icon colors."""
        accent = self.config.get("accent_color", DEFAULT_ACCENT)
        _inactive = _t("#7e7e88", "#71717a")   # same muted pair as cardSizeVal
        for i, (btn, icon_name) in enumerate(self._tab_btns):
            active = (i == idx)
            btn.setChecked(active)
            btn.setIcon(ph_icon(icon_name, 15, accent if active else _inactive))
        # Leaving Integrations stops the clipboard watcher — it should never
        # outlive the page that armed it.
        if hasattr(self, "_gog_clip_armed") and self._stack.currentIndex() != idx:
            self._disarm_gog_clipboard()
        self._stack.setCurrentIndex(idx)
        self._panel.set_active_tab(idx)

    def _section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("cardTitle")
        return lbl

    def _set_pill(self, pill: QLabel, text: str, state: str):
        """Set a status pill's text + pillState and force a style repolish.
        Centralizes the setText/setProperty/unpolish/polish/setFixedHeight
        incantation that was duplicated across every status refresher."""
        pill.setText(text)
        pill.setProperty("pillState", state)
        pill.style().unpolish(pill)
        pill.style().polish(pill)
        pill.setFixedHeight(20)
        # Let the pill re-fit to the new text (Preferred width, capped at its
        # maximumWidth, growing into the row's stretch). The visual breathing
        # room comes from the QSS horizontal padding on #settingsPill, which
        # pads the paint rect WITHOUT being subtracted from the text-draw area
        # (unlike contentsMargins, which is — that was the clip). No per-string
        # width forcing here: setMinimumWidth/setFixedWidth per text spiked the
        # ROW's minimum width, which broke the 50/50 top-row split and shoved
        # the accent card. 12-07.
        pill.updateGeometry()

    def _refresh_swatch_borders(self):
        """Re-apply the accent swatch selection rings. The ring color depends on
        the active theme, so this must run after a theme switch — otherwise the
        selected swatch keeps a stale (e.g. white-on-light) border."""
        sel_brd = "#18181b" if self.config.get("theme", "dark") == "light" else "#ffffff"
        for hex_color, btn in self._accent_btns:
            selected = (hex_color == self._accent_color)
            btn.setStyleSheet(
                f"background:{hex_color}; border-radius:5px; border:2px solid "
                f"{sel_brd if selected else 'transparent'};"
            )

    def _toggle_key_visibility(self, field: QLineEdit, btn: QPushButton):
        if field.echoMode() == QLineEdit.EchoMode.Password:
            field.setEchoMode(QLineEdit.EchoMode.Normal)
            btn.setIcon(ph_icon("eye-slash", 22))
            btn.setText("")
        else:
            field.setEchoMode(QLineEdit.EchoMode.Password)
            btn.setIcon(ph_icon("eye", 22))
            btn.setText("")

    def _add_env_row(self, key: str = "", value: str = ""):
        """Add one KEY / VALUE row to the global env grid."""
        row_widget = QWidget()
        row_widget.setObjectName("envGridRow")
        rl = QHBoxLayout(row_widget)
        rl.setContentsMargins(0, 3, 0, 3)
        rl.setSpacing(8)
        key_input = QLineEdit(key)
        key_input.setObjectName("dlgInputMono")
        key_input.setPlaceholderText("KEY")
        val_input = QLineEdit(value)
        val_input.setObjectName("dlgInputMono")
        val_input.setPlaceholderText("value")
        del_btn = QPushButton()
        del_btn.setIcon(ph_icon("trash-simple", 22))
        del_btn.setObjectName("envDelBtn")
        del_btn.setFixedWidth(28)
        del_btn.setFixedHeight(28)
        del_btn.setToolTip(tips.REMOVE_VAR)
        del_btn.clicked.connect(lambda: self._remove_env_row(row_widget))
        # Live reserved-key validation. These vars are computed by NAGO and
        # dropped at launch (see NAGO_MANAGED_ENV); previously a reserved key
        # typed here just sat looking active and silently did nothing. Flag it
        # at type time instead, while the user is still looking at the field.
        def _validate_key(_txt=None, _inp=key_input):
            bad = _inp.text().strip().upper() in NAGO_MANAGED_ENV
            _inp.setProperty("envKeyBad", bad)
            _inp.setToolTip(
                tips.ENV_MANAGED if bad else "")
            _st = _inp.style()
            _st.unpolish(_inp)
            _st.polish(_inp)
        key_input.textChanged.connect(_validate_key)
        _validate_key()
        rl.addWidget(key_input, 13)
        rl.addWidget(val_input, 7)
        rl.addWidget(del_btn)
        # Tag the two fields explicitly. _collect_global_env used to identify
        # them positionally via findChildren()[0]/[1], which was correct only
        # because they happen to be constructed key-then-value and are the only
        # QLineEdits in the row. Adding a third field (or nesting one inside a
        # container — findChildren recurses) would silently shift the indices
        # and save mangled env vars with no error. Named refs are order-proof.
        row_widget._key_input = key_input
        row_widget._val_input = val_input
        _at = self._env_rows_layout.indexOf(self._env_add_row)
        if _at >= 0:
            self._env_rows_layout.insertWidget(_at, row_widget)
        else:
            self._env_rows_layout.addWidget(row_widget)

    def _place_env_sb(self):
        """Put the env list's scrollbar in the section's right padding, level
        with the list; shown only while the list scrolls and is on screen."""
        sb = getattr(self, "_env_ext_sb", None)
        sc = getattr(self, "_v2_env_scroll", None)
        pane = getattr(self, "_env_sb_pane", None)
        if sb is None or sc is None or pane is None:
            return
        src = sc.verticalScrollBar()
        sb.setPageStep(src.pageStep())
        sb.setSingleStep(src.singleStep())
        on = src.maximum() > 0 and sc.isVisible()
        if on:
            w = 6                           # the stylesheet's scrollbar width
            tl = sc.mapTo(pane, QPoint(0, 0))
            right = tl.x() + sc.width()
            x = right + max(0, (pane.width() - right - w) // 2)
            top, bot = getattr(self, "_env_vp_pad", (0, 0))
            sb.setGeometry(x, tl.y() + top, w, max(0, sc.height() - top - bot))
            sb.raise_()
        sb.setVisible(on)

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "_v2_env_scroll", None) or obj is getattr(self, "_env_sb_pane", None):
            if ev.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show,
                             QEvent.Type.Hide):
                QTimer.singleShot(0, self._place_env_sb)
        return super().eventFilter(obj, ev)

    def _on_env_add(self):
        """+ : a new empty row, scrolled into view with the + under it, and
        its KEY field focused."""
        self._add_env_row("", "")
        sc = getattr(self, "_v2_env_scroll", None)
        _at = self._env_rows_layout.indexOf(self._env_add_row)
        new = self._env_rows_layout.itemAt(_at - 1).widget() if _at > 0 else None

        if sc is not None:
            # The list's height (and scroll range) only updates once the
            # layout has run: scroll to the end when the range grows.
            sb = sc.verticalScrollBar()

            def _to_end(_lo=0, hi=None, sb=sb):
                try:
                    sb.rangeChanged.disconnect(_to_end)
                except TypeError:
                    pass                # already done
                sb.setValue(sb.maximum() if hi is None else hi)
            sb.rangeChanged.connect(_to_end)
            # Also once the layout pass is surely over: if the range didn't
            # change (the list still fits), this just unhooks the handler.
            QTimer.singleShot(50, _to_end)
        if new is not None and getattr(new, "_key_input", None) is not None:
            new._key_input.setFocus()

    def _remove_env_row(self, row_widget: QWidget):
        # Hide first: deleteLater() only runs on the next event-loop pass, and
        # until then the detached row keeps painting at its old spot, under
        # the rows the layout slides up into it.
        self._env_rows_layout.removeWidget(row_widget)
        row_widget.hide()
        row_widget.deleteLater()

    def _collect_global_env(self) -> str:
        """Collect all KEY=VALUE rows from the grid into a newline-separated string."""
        lines = []
        for i in range(self._env_rows_layout.count()):
            w = self._env_rows_layout.itemAt(i).widget()
            if w is None:
                continue
            # Read the fields by their explicit tags (set in _add_env_row), not
            # by findChildren() position. getattr guards against a row widget
            # that somehow isn't one of ours.
            key_input = getattr(w, "_key_input", None)
            val_input = getattr(w, "_val_input", None)
            if key_input is None or val_input is None:
                continue
            k = key_input.text().strip()
            v = val_input.text().strip()
            if k:
                lines.append(f"{k}={v}")
        return "\n".join(lines)

    def _set_opti_manager(self, cfg):
        self._opti_mgr_combo.setCurrentIndex(1 if cfg.get("optiscaler_manager") == "proton" else 0)

    def revert(self):
        """Reset all fields to the last saved config values. Called when navigating
        away from Settings without saving."""
        cfg = self.config

        # Cancel any pending accent debounce first — otherwise an 80ms timer
        # armed by a just-clicked swatch fires AFTER this revert and repaints
        # the discarded accent app-wide (config says otherwise). BUG, 12-07.
        if hasattr(self, "_accent_timer"):
            self._accent_timer.stop()

        # API keys
        self.key_input.setText(cfg.get("sgdb_key", ""))
        self.steam_key_input.setText(cfg.get("steam_api_key", ""))
        self.comet_username_input.setText(cfg.get("comet_username", ""))
        self.nwjs_path_input.setText(cfg.get("nwjs_path", ""))

        # Proton selector
        self.proton_selector._set_current(cfg.get("default_proton", ""))

        # umu default toggle removed — umu is unconditional for Proton

        # Prefix path
        self.prefix_path_input.setText(cfg.get("prefixes_path", ""))

        # Card size slider
        self._card_size_slider.setValue(int(cfg.get("card_width", theme_mod.CARD_W)))

        # Global env grid — clear all rows and rebuild from saved config
        for i in reversed(range(self._env_rows_layout.count())):
            w = self._env_rows_layout.itemAt(i).widget()
            if w is not None and w is not self._env_add_row:
                self._env_rows_layout.removeWidget(w)
                w.hide()
                w.deleteLater()
        pairs = list(parse_env_lines(cfg.get("global_env", "")).items())
        if not pairs:
            pairs = [("", "")]
        for k, v in pairs:
            self._add_env_row(k, v)

        # Accent color
        saved_accent = cfg.get("accent_color", DEFAULT_ACCENT)
        live_accent  = self._accent_color          # capture before overwrite
        self._accent_color = saved_accent
        self._refresh_swatch_borders()
        # Only reparse the stylesheet if the live preview actually differed from saved
        if live_accent != saved_accent:
            _apply_stylesheet(QApplication.instance(), {**cfg, "accent_color": saved_accent})

        # Tray / appearance checkboxes
        self._tray_on_game_run.setChecked(bool(cfg.get("tray_on_game_run", False)))
        self._tray_on_close.setChecked(bool(cfg.get("tray_on_close", False)))
        self._tray_show_on_exit.setChecked(bool(cfg.get("tray_show_on_exit", True)))
        self._show_play_btn_chk.setChecked(bool(cfg.get("show_play_button", True)))
        self._show_rating_chk.setChecked(bool(cfg.get("show_rating", True)))
        self._smooth_scroll_chk.setChecked(bool(cfg.get("smooth_scroll", True)))
        self._hover_details_chk.setChecked(bool(cfg.get("card_hover_details", True)))
        self._pg_shader_cache_chk.setChecked(bool(cfg.get("per_game_shader_cache", False)))
        self._set_scale_combo(cfg)
        self._set_opti_manager(cfg)
        self._light_theme_chk.setChecked(cfg.get("theme", "dark") == "light")

    def _pick_accent(self, color: str):
        """Apply accent immediately — persisted only when Save is clicked."""
        self._accent_color = color
        self._refresh_swatch_borders()
        # Debounce: cancel any pending stylesheet application and restart the
        # timer. Only the final click in a rapid sequence triggers the full
        # app.setStyleSheet() call, which is expensive on large libraries.
        if not hasattr(self, "_accent_timer"):
            self._accent_timer = QTimer(self)
            self._accent_timer.setSingleShot(True)
            self._accent_timer.timeout.connect(
                lambda: _apply_stylesheet(
                    QApplication.instance(),
                    {**self.config, "accent_color": self._accent_color}
                )
            )
        self._accent_timer.start(80)

    def _make_count_pill_settings(self, count: int) -> QLabel:
        lbl = QLabel(f"{count} found" if count else "none found")
        lbl.setObjectName("settingsPill")
        lbl.setProperty("pillState", "ok" if count else "error")
        lbl.style().unpolish(lbl)
        lbl.style().polish(lbl)
        lbl.setFixedHeight(20)
        return lbl

    def _refresh_proton_count_pill(self):
        count = len(self.proton_selector._installs)
        self._set_pill(self._count_pill, f"{count} found" if count else "none found",
                       "ok" if count else "error")

    def _refresh_count_pill_theme(self):
        """Re-apply count pill colors after a theme change.
        Identical to _refresh_proton_count_pill — kept as a named alias so the
        theme-change call site reads intentionally."""
        self._refresh_proton_count_pill()

    def _validate_prefix_path(self, path: str):
        """Return (ok, error_message) for the Wine prefixes location.
        Empty is always valid (= NAGO's default folder). A non-empty path must
        either be an existing writable directory, or be creatable — i.e. its
        nearest existing ancestor is a writable directory."""
        if not path:
            return True, ""
        p = Path(os.path.expanduser(path))
        # Reject relative paths. get_prefixes_root() expands ~ and env vars but
        # leaves a relative path relative, so it resolves against NAGO's CWD —
        # a terminal launch from ~ and a .desktop launch land on different
        # prefix roots and games "lose" their prefixes. BUG, 12-07. Note: the
        # expanduser() above already absolutized a leading ~, so this only
        # catches genuinely relative input like "games/prefixes".
        if not p.is_absolute():
            return False, ("That path is relative.\n\nUse an absolute path (starting "
                           "with / or ~) so prefixes land in the same place no matter "
                           "how NAGO is launched.")
        if p.exists():
            if not p.is_dir():
                return False, "That path points to a file, not a folder.\n\nPick a directory for the Wine prefixes."
            if not os.access(p, os.W_OK):
                return False, "That folder isn't writable.\n\nNAGO needs write access to create per-game prefixes there."
            return True, ""
        # Doesn't exist yet — walk up to the nearest existing ancestor.
        ancestor = p.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.exists() or not ancestor.is_dir():
            return False, "That path is invalid — the parent folder doesn't exist."
        if not os.access(ancestor, os.W_OK):
            return False, "NAGO can't create the prefixes folder there — the location isn't writable."
        return True, ""

    def _save(self):
        self._last_save_ok = False
        # Validate the prefixes path up front. If it's bad, abort the whole save
        # before touching anything so a single bad field can't half-persist.
        prefix_path = self.prefix_path_input.text().strip()
        # Store a stable path when a terminal-only variable supplies the root.
        # A later desktop launch may not inherit that variable.
        if prefix_path.startswith("$"):
            prefix_path = os.path.expandvars(prefix_path)
        ok, err = self._validate_prefix_path(prefix_path)
        if not ok:
            NAGOMessageBox.warning(self, "Invalid Prefixes Location", err)
            self._v2_go("wine")
            self.prefix_path_input.setFocus()
            self.prefix_path_input.selectAll()
            return
        # Create the custom prefixes folder now, while the user is pointing at
        # it. Validation accepts a not-yet-existing (but creatable) folder, and
        # prepare_prefix_for_run refuses to create a missing parent outside
        # NAGO's default folder — so a custom folder that's missing at run time
        # reliably means an unmounted drive, not "never created".
        if prefix_path:
            try:
                Path(os.path.expandvars(os.path.expanduser(prefix_path))).mkdir(
                    parents=True, exist_ok=True)
            except OSError as e:
                NAGOMessageBox.warning(self, "Invalid Prefixes Location",
                                       f"Couldn't create the prefixes folder:\n\n{e}")
                self._v2_go("wine")
                self.prefix_path_input.setFocus()
                return
        # Cancel any pending accent debounce — _on_config_saved will apply
        # the stylesheet once, no need for a second application right after.
        if hasattr(self, "_accent_timer"):
            self._accent_timer.stop()
        # Merge-save ONLY the keys this page owns. Other components (install
        # workers, file dialogs, window geometry) may have written since this
        # page snapshotted config; a full-dict save would revert them. See
        # merge_save_config(). self.config is refreshed from the merged result.
        # Saving ends the login flow as far as the watcher is concerned — it
        # never survives a Save, even if the two-minute window has not expired.
        self._disarm_gog_clipboard()
        owned = {
            "sgdb_key":         self.key_input.text().strip().strip('"').strip("'"),
            "steam_api_key":    self.steam_key_input.text().strip().strip('"').strip("'"),
            "default_proton":   self.proton_selector.selected_path(),
            "prefixes_path":    prefix_path,
            "global_env":       self._collect_global_env(),
            "accent_color":     self._accent_color,
            "card_width":       self._card_size_slider.value(),
            "show_play_button": self._show_play_btn_chk.isChecked(),
            "show_rating":      self._show_rating_chk.isChecked(),
            "smooth_scroll":    self._smooth_scroll_chk.isChecked(),
            "card_hover_details": self._hover_details_chk.isChecked(),
            "theme":            "light" if self._light_theme_chk.isChecked() else "dark",
            "tray_on_game_run": self._tray_on_game_run.isChecked(),
            "tray_on_close":    self._tray_on_close.isChecked(),
            "tray_show_on_exit": self._tray_show_on_exit.isChecked(),
            "per_game_shader_cache": self._pg_shader_cache_chk.isChecked(),
            "prefix_scale":     self._scale_combo.currentData() or "auto",
            "comet_username":   self.comet_username_input.text().strip(),
            "nwjs_path":        self._nwjs_path_for_save(),
            "optiscaler_manager": self._opti_mgr_combo.currentData() or "nago",
        }
        try:
            self.config = merge_save_config(owned)
        except (OSError, ValueError, TypeError) as exc:
            _NAGOLog.session(f"[error] Settings save failed ({type(exc).__name__})")
            NAGOMessageBox.warning(self, "Settings Not Saved",
                                   "Could not save settings. Check disk space and permissions, then retry.")
            return
        self._last_save_ok = True
        self.config_saved.emit(self.config)

    def _set_scale_combo(self, cfg: dict):
        i = self._scale_combo.findData(str(cfg.get("prefix_scale", "auto")))
        self._scale_combo.setCurrentIndex(i if i != -1 else 0)

    def _browse_prefix_path(self):
        start = self.prefix_path_input.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "Select Prefixes Folder", start)
        if path:
            self.prefix_path_input.setText(path)

    def _nwjs_path_for_save(self) -> str:
        """Value written to config, with the execute bit ensured on the way
        out — covers a hand-typed path that never went through Browse."""
        _p = self.nwjs_path_input.text().strip()
        if _p and not self._nwjs_path_problem(_p):   # never chmod a wrong pick
            self._ensure_nwjs_executable(_p)
        return _p

    @staticmethod
    def _ensure_nwjs_executable(path: str) -> None:
        """chmod +x the NW.js binary if it lacks the bit.

        The tarball from nwjs.io preserves the bit, but it is routinely lost
        via a file manager extract, a copy across filesystems, or a sync tool.
        Doing it here rather than telling the user to run chmod is consistent
        with what already happens anyway: for an NW.js entry exe_path IS this
        binary, and the native launch branch chmods exe_path unconditionally
        before running it. Reporting "not executable" in the hint described a
        state NAGO was about to fix on its own.

        Called on Browse and on settings save — both explicit user acts
        designating this file as an executable. NOT called from the hint
        refresh, which fires on every keystroke: chmod-ing whatever partial
        path happens to match a real file is a silent permission change the
        user never asked for.
        """
        try:
            _p = Path(path)
            if _p.is_file() and not os.access(path, os.X_OK):
                _p.chmod(_p.stat().st_mode | 0o111)
        except Exception:
            pass  # hint will still report the state; launch path retries

    def _browse_nwjs_path(self):
        # Starting folder, most specific first:
        #   1. the folder the field already points at — re-picking should land
        #      among the NW.js files, not somewhere else entirely
        #   2. last_browse_dir — the shared "where you were last browsing" key
        #      the game-exe browse already reads and writes
        #   3. $HOME
        # The chosen folder is written back to last_browse_dir, matching the
        # exe browse. Consequence worth knowing: after picking the runtime, the
        # next Add Game browse opens here too. That is what sharing one key
        # means; a private key would keep the two apart but would also stop
        # this dialog inheriting where you already were.
        _cur = self.nwjs_path_input.text().strip()
        start = (str(Path(_cur).parent) if _cur
                 else (self.config.get("last_browse_dir", "") or str(Path.home())))
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select the NW.js runtime — the file named "nw"', start)
        if path:
            # Not for a file the pill is about to call wrong (nw.exe, a .pak…):
            # picking the wrong file shouldn't change its permissions.
            if not self._nwjs_path_problem(path):
                self._ensure_nwjs_executable(path)
            self.nwjs_path_input.setText(path)
            self.config["last_browse_dir"] = str(Path(path).parent)
            merge_save_config({"last_browse_dir": self.config["last_browse_dir"]})

    @staticmethod
    def _nwjs_path_problem(path: str) -> str:
        """Return a specific complaint about a chosen path, or "" if it looks
        like the NW.js binary.

        The pick is ACCEPTED either way — the pill just turns red. Rejecting a
        file the user explicitly chose would be worse than naming the problem,
        because this is a heuristic: a renamed or repackaged binary is still
        valid and only the user can know that.

        nw.exe is called out by name because it is the likely mistake — the
        nwjs.io downloads page offers Windows and Linux side by side, and the
        Windows archive has the same layout.
        """
        _p = Path(path)
        _n = _p.name.lower()
        if _p.is_dir():
            return "That's a folder — pick the \u201cnw\u201d file inside it"
        if _n.endswith(".exe"):
            return "That's the Windows build — download the Linux one"
        if _p.suffix.lower() in (".pak", ".so", ".dat", ".json", ".dll", ".bin", ".txt"):
            return f"That's a {_p.suffix.lower()} file — pick \u201cnw\u201d instead"
        if _n not in ("nw", "nwjs"):
            return f"Expected a file named \u201cnw\u201d, got \u201c{_p.name}\u201d"
        return ""

    def _refresh_nwjs_hint(self):
        """Paint the state pill. Existence + a name sanity check; the execute
        bit is handled by _ensure_nwjs_executable on Browse and on save, so
        there is no "found but not executable" state left for the user to act
        on. Running `nw --version` to report a real version would put a
        subprocess on every keystroke, which is why this stays cheap.

        pillState drives the colour via the qss: ok green, error red, pending
        grey. Not-set is pending rather than error — nothing is wrong, the
        feature simply isn't configured and RPG Maker games run under Proton.
        """
        _p = self.nwjs_path_input.text().strip()
        _problem = ""
        if not _p:
            _text, _state = "Not set", "pending"
        elif not Path(_p).exists():
            _text, _state = "File not found", "error"
        else:
            _problem = self._nwjs_path_problem(_p)
            _text, _state = ("Wrong file", "error") if _problem else ("Ready", "ok")
        # The pill sits in a one-line Tools row, so it carries a short state;
        # the specific complaint goes to its tooltip.
        self._nwjs_hint.setToolTip(
            _problem or (tips.NWJS_UNSET if not _p else ""))
        self._nwjs_hint.setText(_text)
        self._nwjs_hint.setProperty("pillState", _state)
        # Qt does not restyle on a property change by itself — unpolish/polish
        # is what makes the [pillState="..."] selector re-evaluate.
        self._nwjs_hint.style().unpolish(self._nwjs_hint)
        self._nwjs_hint.style().polish(self._nwjs_hint)

    def _refresh_umu_status(self):
        """Repaint the umu row for its install state. Sets the button to its
        IDLE role (check when installed, install when not). Never fires a
        network check — that only happens on a button press. 12-07."""
        kind = umu_install_kind()
        version = get_umu_version()
        active_path = find_umu_run()
        self._umu_stage = "idle"      # two-stage state: idle | update

        if kind == "system":
            self._set_pill(self._umu_ver_pill, version or "…", "ok")
            self._umu_ver_pill.show()
            if not version:
                self._start_version_subprocess_worker(active_path)
        elif kind == "managed":
            self._set_pill(self._umu_ver_pill, version or "…", "ok")
            self._umu_ver_pill.show()
        else:
            self._set_pill(self._umu_ver_pill, "Not installed", "error")
            self._umu_ver_pill.show()
        # umu_install_kind() returns '' when nothing is installed — this used
        # to compare against "none", so a missing umu showed "Check".
        self._set_umu_btn_role("check" if kind else "install")
        self._umu_install_btn.setEnabled(True)

    def _set_umu_btn_role(self, role: str):
        """Set the umu button's icon + tooltip for its current role.
        role: 'check' (idle, installed), 'install' (not installed OR update
        found — the actual download press)."""
        self._umu_btn_role = role
        if role == "check":
            self._umu_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._umu_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._umu_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._umu_install_btn.setToolTip(
                tips.INSTALL_UPDATE if self._umu_stage == "update" else tips.install("umu-launcher"))

    def _on_umu_btn(self):
        """Button dispatcher: check when idle, install when an update is staged
        (or when nothing is installed yet)."""
        role = getattr(self, "_umu_btn_role", "install")
        if role == "check":
            self._check_umu_latest(get_umu_version())
        else:
            self._install_umu()

    def _check_umu_latest(self, version: str):
        """Start the background GitHub latest-release check for umu.
        Fired only by the check button (never on Settings open). 12-07."""
        # Cancel any pending 'up to date'/'failed' revert so it can't clobber
        # this fresh check's pill/state mid-flight.
        if hasattr(self, "_umu_revert_timer"):
            self._umu_revert_timer.stop()
        # Cancel any in-flight previous check. DON'T wait() — the worker's
        # run() is a blocking HTTP GET with no event loop, so wait() would
        # freeze the GUI thread. Disconnect + orphan; finished→deleteLater
        # owns its lifetime. 12-07.
        old = getattr(self, "_umu_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._umu_install_btn.setEnabled(False)
        self._set_pill(self._umu_ver_pill, "checking…", "pending")
        self._umu_check_current = version
        self._umu_check_worker = UmuLatestVersionWorker()
        self._umu_check_worker.got_version.connect(self._on_umu_version_check)
        self._umu_check_worker.finished.connect(self._umu_check_worker.deleteLater)
        # Identity-guarded clear: an ORPHANED previous check finishing after
        # this one started must not null the slot holding the NEW worker —
        # that un-tracks the live check, so the next press can't cancel it
        # and two checks race the pill (stale "Up to date" over a staged
        # update). Same clobber family as _upscaler_worker.
        _w = self._umu_check_worker
        _w.finished.connect(
            lambda w=_w: self._umu_check_worker is w
            and setattr(self, "_umu_check_worker", None))
        self._umu_check_worker.start()

    def _start_version_subprocess_worker(self, active_path: str):
        """Run umu-run --version in background and update the status label."""
        old = getattr(self, "_umu_ver_worker", None)
        if old is not None and old.isRunning():
            return  # already in flight
        self._umu_ver_worker = UmuVersionSubprocessWorker()
        def _on_ver(ver: str):
            try:
                prefix._umu_version_cache = ver or "installed"
                self._set_pill(self._umu_ver_pill, prefix._umu_version_cache, "ok")
            except RuntimeError:
                pass
        self._umu_ver_worker.got_version.connect(_on_ver)
        self._umu_ver_worker.finished.connect(self._umu_ver_worker.deleteLater)
        self._umu_ver_worker.finished.connect(
            lambda: setattr(self, "_umu_ver_worker", None))
        self._umu_ver_worker.start()

    def _on_umu_version_check(self, latest: str):
        # Bail out gracefully if the widget was destroyed while the worker was running
        try:
            current = getattr(self, "_umu_check_current", "")
            self._on_latest_umu_version(current, latest)
        except RuntimeError:
            # The C++ widget has been deleted — nothing to update
            return

    def _on_latest_umu_version(self, current: str, latest: str):
        self._umu_install_btn.setEnabled(True)
        if not latest:
            # Network/parse failure — brief notice, stay in check role.
            self._set_pill(self._umu_ver_pill, "Check failed", "error")
            self._umu_revert_after(lambda: self._set_pill(
                self._umu_ver_pill, current or "…", "ok"))
            return
        cur_clean = (current or "").lstrip("v").strip()
        lat_clean = latest.lstrip("v").strip()
        try:
            if cur_clean == lat_clean:
                # Up to date — show briefly, then revert pill to the version.
                self._set_pill(self._umu_ver_pill, "Up to date", "ok")
                self._umu_revert_after(lambda: self._set_pill(
                    self._umu_ver_pill, current or "…", "ok"))
            else:
                # Update available — stage the install role.
                self._umu_stage = "update"
                self._set_pill(self._umu_ver_pill, f"{current} → {latest}", "warn")
                self._set_umu_btn_role("install")
        except RuntimeError:
            pass

    def _umu_revert_after(self, fn, ms: int = 3000):
        """Run fn after ms (default 3s), cancelling any previous pending revert.
        Used for the transient 'Up to date' / 'Check failed' pill states so a
        rapid second check press doesn't race the revert."""
        if not hasattr(self, "_umu_revert_timer"):
            self._umu_revert_timer = QTimer(self)
            self._umu_revert_timer.setSingleShot(True)
        try:
            self._umu_revert_timer.timeout.disconnect()
        except Exception:
            pass
        self._umu_revert_timer.timeout.connect(fn)
        self._umu_revert_timer.start(ms)

    def _install_umu(self):
        self._umu_install_btn.setEnabled(False)
        self._set_pill(self._umu_ver_pill, "…", "pending")

        self._umu_worker = UmuInstallWorker()
        self._umu_worker.progress.connect(
            lambda msg: self._umu_ver_pill.setText(msg)
        )
        self._umu_worker.finished_ok.connect(self._on_umu_installed)
        self._umu_worker.failed.connect(self._on_umu_install_failed)
        self._umu_worker.finished.connect(self._umu_worker.deleteLater)
        self._umu_worker.start()

    def _on_umu_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        # The worker wrote umu_version to disk — invalidate the module-level
        # cache so _refresh_umu_status() picks up the freshly installed version.
        _invalidate_umu_version_cache()
        self.config = load_config()
        self._refresh_umu_status()
        self._umu_install_btn.clearFocus()

    def _on_umu_install_failed(self, error: str):
        _invalidate_umu_version_cache()
        self._refresh_umu_status()
        self._umu_install_btn.clearFocus()
        NAGOMessageBox.critical(self, "Install Failed", error)


    # ── Winetricks ────────────────────────────────────────────────────────────

    def _refresh_winetricks_status(self):
        kind    = winetricks_install_kind()
        version = get_winetricks_version()

        if kind == "managed":
            self._set_pill(self._wt_ver_pill, version or "…", "ok")
            self._wt_install_btn.setToolTip(tips.update("Winetricks"))
        elif kind == "system":
            self._set_pill(self._wt_ver_pill, version or "…", "ok")
            self._wt_install_btn.setToolTip(tips.WT_FETCH)
        else:
            self._set_pill(self._wt_ver_pill, "Not installed", "error")
            self._wt_install_btn.setToolTip(tips.install("Winetricks"))
        self._wt_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._wt_install_btn.setEnabled(True)

    def _install_winetricks(self):
        self._wt_before = (winetricks_install_kind(), get_winetricks_version())
        self._wt_install_btn.setEnabled(False)
        self._set_pill(self._wt_ver_pill, "…", "pending")

        self._wt_worker = WinetricksInstallWorker()
        # Route progress to the visible pill — umu/ludusavi do the same. The
        # old _wt_status_lbl is hidden, so progress was invisible during install.
        self._wt_worker.progress.connect(
            lambda msg: self._wt_ver_pill.setText(msg)
        )
        self._wt_worker.finished_ok.connect(self._on_winetricks_installed)
        self._wt_worker.failed.connect(self._on_winetricks_install_failed)
        self._wt_worker.finished.connect(self._wt_worker.deleteLater)
        self._wt_worker.start()

    def _on_winetricks_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        _invalidate_winetricks_version_cache()
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()
        # Same managed copy, same version → nothing was downloaded. Say so for
        # 3 s; the row used to snap straight back with no sign it had checked.
        _kind, _ver = getattr(self, "_wt_before", ("", ""))
        if _kind == "managed" and _ver and _ver == get_winetricks_version():
            self._set_pill(self._wt_ver_pill, "Up to date", "ok")

            def _back(v=_ver):
                try:
                    if self._wt_ver_pill.text() == "Up to date":
                        self._set_pill(self._wt_ver_pill, v, "ok")
                except RuntimeError:
                    pass
            QTimer.singleShot(3000, _back)

    def _on_winetricks_install_failed(self, error: str):
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()
        NAGOMessageBox.warning(self, "Install Failed",
                            f"Couldn't download winetricks.\n\n{error}")

    # ── Ludusavi ──────────────────────────────────────────────────────────────
    def _refresh_ludusavi_status(self):
        """Repaint the ludusavi row. Sets the button to its IDLE role (check
        when installed, install when not). Never fires a network check — that
        happens only on a button press, mirroring umu. 12-07."""
        kind    = ludusavi_install_kind()
        version = get_ludusavi_version()
        self._lud_stage = "idle"      # idle | update

        if kind in ("managed", "system"):
            self._set_pill(self._lud_ver_pill, version or "…", "ok")
        else:
            self._set_pill(self._lud_ver_pill, "Not installed", "error")
        self._set_lud_btn_role("check" if kind else "install")   # '' = not installed
        self._lud_install_btn.setEnabled(True)

    def _set_lud_btn_role(self, role: str):
        self._lud_btn_role = role
        if role == "check":
            self._lud_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._lud_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._lud_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._lud_install_btn.setToolTip(
                tips.INSTALL_UPDATE if self._lud_stage == "update" else tips.install("Ludusavi"))

    # ── comet / GOG ───────────────────────────────────────────────────────────
    def _refresh_comet_status(self):
        """Pill + button role from the installed binary; login row from creds.
        Purely local — no network call on Settings open, same rule as the
        other tool cards."""
        ver = get_comet_version()
        self._comet_stage = "idle"
        if ver:
            self._set_pill(self._comet_ver_pill, ver, "ok")
            self._set_comet_btn_role("check")
        else:
            self._set_pill(self._comet_ver_pill, "Not installed", "warn")
            self._set_comet_btn_role("install")
        self._refresh_gog_login_state()
        self._sync_gog_block(bool(ver))

    def _sync_gog_block(self, installed: bool):
        """The GOG sign-in and player name only matter to comet: greyed out
        until it's installed. Sign out stays usable, so a leftover sign-in can
        always be removed."""
        if not hasattr(self, "_gog_block"):
            return
        for w in (self._gog_open_btn, self._gog_code_input, self._gog_submit_btn,
                  self.comet_username_input):
            w.setEnabled(installed)
        self._comet_ready = installed
        self._gog_note.setText(
            "Sign-in applies right away, not on Save" if installed
            else "Install comet to sign in to GOG")

    def _set_comet_btn_role(self, role: str):
        self._comet_btn_role = role
        if role == "check":
            self._comet_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._comet_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._comet_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._comet_install_btn.setToolTip(
                tips.INSTALL_UPDATE if getattr(self, "_comet_stage", "idle") == "update" else tips.install("comet"))

    def _refresh_gog_login_state(self):
        """Show sign-in vs signed-in. gog_is_logged_in() only checks that a
        refresh token is on disk — it deliberately does not call GOG, so this
        stays free to run on every Settings open."""
        logged_in = gog_is_logged_in()
        for w in (self._gog_code_input,
                  self._gog_open_btn, self._gog_submit_btn):
            w.setVisible(not logged_in)
        self._gog_logout_btn.setVisible(logged_in)
        # The whole sign-in row folds away once signed in (not just its
        # buttons), so it leaves no empty gap.
        if getattr(self, "_gog_signin_row", None) is not None:
            self._gog_signin_row.setVisible(not logged_in)
        if logged_in:
            name = self.comet_username_input.text().strip()
            self._gog_status(f"Signed in as {name}." if name else "Signed in.")
        else:
            self._gog_status("Not signed in.")

    def _gog_status(self, text: str, full: str = ""):
        """Set the GOG row's status text, mirroring it into the tooltip.

        The status label shares one row with the code input and cannot wrap
        (a wrapping label would grow the row's height, not its width), so a
        long message is clipped on screen. `full` carries the untruncated
        wording to the tooltip; when omitted the visible text is used, which
        still recovers anything the row is too narrow to show."""
        try:
            self._gog_status_lbl.setText(text)
            self._gog_status_lbl.setToolTip(full or text)
            # On screen: the note line under the GOG block. The routine
            # signed-in / signed-out states put its usual hint back; anything
            # else (progress, errors) shows in full — it wraps there.
            note = getattr(self, "_gog_note", None)
            if note is not None:
                if text.startswith("Signed in") or text == "Not signed in.":
                    self._sync_gog_block(getattr(self, "_comet_ready", True))
                else:
                    note.setText(full or text)
        except RuntimeError:
            pass

    def _on_comet_btn(self):
        if getattr(self, "_comet_btn_role", "install") == "check":
            self._check_comet_latest(get_comet_version())
        else:
            self._install_comet()

    def _check_comet_latest(self, version: str):
        old = getattr(self, "_comet_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._comet_install_btn.setEnabled(False)
        self._set_pill(self._comet_ver_pill, "checking…", "pending")
        self._comet_check_current = version
        self._comet_check_worker = CometLatestVersionWorker()
        self._comet_check_worker.got_version.connect(self._on_comet_version_check)
        self._comet_check_worker.finished.connect(
            self._comet_check_worker.deleteLater)
        # Identity-guarded clear — mirrors the umu/ludusavi race guard.
        _w = self._comet_check_worker
        _w.finished.connect(
            lambda w=_w: self._comet_check_worker is w
            and setattr(self, "_comet_check_worker", None))
        self._comet_check_worker.start()

    def _on_comet_version_check(self, latest: str):
        # Widget may be gone if the app quit during the blocking GET.
        try:
            current = getattr(self, "_comet_check_current", "")
            self._comet_install_btn.setEnabled(True)
            # Transient states go back to the version after 3 s, like the umu
            # and Ludusavi rows — they used to stay until Settings reopened.
            def _back():
                try:
                    if getattr(self, "_comet_stage", "idle") == "idle":
                        self._set_pill(self._comet_ver_pill, current or "…", "ok")
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(self._comet_ver_pill, "Check failed", "error")
                QTimer.singleShot(3000, _back)
                return
            if (current or "").lstrip("v").strip() == latest.lstrip("v").strip():
                self._set_pill(self._comet_ver_pill, "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                self._comet_stage = "update"
                self._set_pill(
                    self._comet_ver_pill, f"{current} → {latest}", "warn")
                self._set_comet_btn_role("install")
        except RuntimeError:
            return

    def _install_comet(self):
        self._comet_install_btn.setEnabled(False)
        self._comet_worker = CometInstallWorker()
        self._comet_worker.progress.connect(
            lambda t: self._set_pill(self._comet_ver_pill, t, "pending"))
        self._comet_worker.finished_ok.connect(self._on_comet_installed)
        self._comet_worker.failed.connect(self._on_comet_install_failed)
        self._comet_worker.finished.connect(self._comet_worker.deleteLater)
        _w = self._comet_worker
        _w.finished.connect(
            lambda w=_w: self._comet_worker is w
            and setattr(self, "_comet_worker", None))
        self._comet_worker.start()

    def _on_comet_installed(self, tag: str):
        ensure_tool_licenses()          # its license into licenses/
        try:
            self._comet_install_btn.setEnabled(True)
            _invalidate_comet_version_cache()
            self._refresh_comet_status()
        except RuntimeError:
            return

    def _on_comet_install_failed(self, msg: str):
        try:
            self._comet_install_btn.setEnabled(True)
            self._set_pill(self._comet_ver_pill, "Failed", "error")
            NAGOMessageBox.warning(self, "comet Install Failed", msg)
        except RuntimeError:
            return

    # ── OptiScaler ────────────────────────────────────────────────────────────
    def _refresh_opti_status(self):
        """Pill + button role from the installed copy. No network on open."""
        ver = get_optiscaler_version()
        self._opti_stage = "idle"
        if ver:
            self._set_pill(self._opti_ver_pill, ver, "ok")
            self._set_opti_btn_role("check")
        else:
            self._set_pill(self._opti_ver_pill, "Not installed", "warn")
            self._set_opti_btn_role("install")

    def _set_opti_btn_role(self, role: str):
        self._opti_btn_role = role
        if role == "check":
            self._opti_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._opti_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._opti_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._opti_install_btn.setToolTip(
                tips.INSTALL_UPDATE if getattr(self, "_opti_stage", "idle") == "update" else tips.install("OptiScaler"))

    def _on_opti_btn(self):
        if getattr(self, "_opti_btn_role", "install") == "check":
            self._check_opti_latest(get_optiscaler_version())
        else:
            self._install_opti()

    def _check_opti_latest(self, version: str):
        old = getattr(self, "_opti_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._opti_install_btn.setEnabled(False)
        self._set_pill(self._opti_ver_pill, "checking…", "pending")
        self._opti_check_current = version
        self._opti_check_worker = OptiScalerLatestVersionWorker()
        self._opti_check_worker.got_version.connect(self._on_opti_version_check)
        self._opti_check_worker.finished.connect(self._opti_check_worker.deleteLater)
        _w = self._opti_check_worker
        _w.finished.connect(
            lambda w=_w: self._opti_check_worker is w
            and setattr(self, "_opti_check_worker", None))
        self._opti_check_worker.start()

    def _on_opti_version_check(self, latest: str):
        try:
            current = getattr(self, "_opti_check_current", "")
            self._opti_install_btn.setEnabled(True)
            shown = current

            def _back():
                try:
                    if getattr(self, "_opti_stage", "idle") == "idle":
                        self._set_pill(self._opti_ver_pill, shown or "…", "ok")
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(self._opti_ver_pill, "Check failed", "error")
                QTimer.singleShot(3000, _back)
                return
            diff = optiscaler_update_text(current, latest)
            if not diff:
                self._set_pill(self._opti_ver_pill, "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                self._opti_stage = "update"
                self._set_pill(self._opti_ver_pill, diff, "warn")
                self._set_opti_btn_role("install")
        except RuntimeError:
            return

    def _install_opti(self):
        self._opti_install_btn.setEnabled(False)
        self._opti_worker = OptiScalerInstallWorker()
        self._opti_worker.progress.connect(
            lambda t: self._set_pill(self._opti_ver_pill, t, "pending"))
        self._opti_worker.finished_ok.connect(self._on_opti_installed)
        self._opti_worker.failed.connect(self._on_opti_install_failed)
        self._opti_worker.finished.connect(self._opti_worker.deleteLater)
        _w = self._opti_worker
        _w.finished.connect(
            lambda w=_w: self._opti_worker is w
            and setattr(self, "_opti_worker", None))
        self._opti_worker.start()

    def _on_opti_installed(self, tag: str):
        ensure_tool_licenses()          # its license into licenses/
        try:
            self._opti_install_btn.setEnabled(True)
            self._refresh_opti_status()
        except RuntimeError:
            return

    def _on_opti_install_failed(self, msg: str):
        try:
            self._opti_install_btn.setEnabled(True)
            self._set_pill(self._opti_ver_pill, "Failed", "error")
            NAGOMessageBox.warning(self, "OptiScaler Install Failed", msg)
        except RuntimeError:
            return

    # ── OptiPatcher and Ultimate ASI Loader ───────────────────────────────────
    # Two small add-ons from their own GitHub projects, each with its own row:
    # same pill + Check/Install button, same flow, so one set of handlers.
    def _xt(self, kind: str) -> dict:
        if kind == "asi":
            return {"pill": self._asi_ver_pill, "btn": self._asi_install_btn,
                    "ver": get_asi_loader_version, "inst": ASILoaderInstallWorker,
                    "latest": ASILoaderLatestVersionWorker, "name": "Ultimate ASI Loader"}
        return {"pill": self._patcher_ver_pill, "btn": self._patcher_install_btn,
                "ver": get_optipatcher_version, "inst": OptiPatcherInstallWorker,
                "latest": OptiPatcherLatestVersionWorker, "name": "OptiPatcher"}

    def _xt_refresh(self, kind: str):
        x = self._xt(kind)
        ver = x["ver"]()
        setattr(self, f"_{kind}_stage", "idle")
        if ver:
            self._set_pill(x["pill"], ver[:10], "ok")
            x["pill"].setToolTip(tips.build(ver))
            self._xt_role(kind, "check")
        else:
            self._set_pill(x["pill"], "Not installed", "warn")
            x["pill"].setToolTip("")
            self._xt_role(kind, "install")

    def _xt_role(self, kind: str, role: str):
        x = self._xt(kind)
        setattr(self, f"_{kind}_btn_role", role)
        if role == "check":
            x["btn"].setIcon(ph_icon("arrows-clockwise", 20))
            x["btn"].setToolTip(tips.CHECK_UPDATES)
        else:
            x["btn"].setIcon(ph_icon("upload-simple", 20))
            x["btn"].setToolTip(
                tips.INSTALL_UPDATE if getattr(self, f"_{kind}_stage", "idle") == "update"
                else tips.install(x["name"]))

    def _xt_btn(self, kind: str):
        x = self._xt(kind)
        x["btn"].setEnabled(False)
        if getattr(self, f"_{kind}_btn_role", "install") == "check":
            self._set_pill(x["pill"], "checking…", "pending")
            w = x["latest"]()
            w.got_version.connect(lambda v, k=kind: self._xt_checked(k, v))
        else:
            w = x["inst"]()
            w.progress.connect(lambda t, p=x["pill"]: self._set_pill(p, t, "pending"))
            w.finished_ok.connect(lambda _v, k=kind: self._xt_installed(k))
            w.failed.connect(lambda m, k=kind: self._xt_failed(k, m))
        attr = f"_{kind}_worker"
        w.finished.connect(w.deleteLater)
        w.finished.connect(lambda w=w, a=attr: getattr(self, a, None) is w
                           and setattr(self, a, None))
        setattr(self, attr, w)
        w.start()

    def _xt_checked(self, kind: str, latest: str):
        try:
            x = self._xt(kind)
            x["btn"].setEnabled(True)
            current = x["ver"]()

            def _back():
                try:
                    if getattr(self, f"_{kind}_stage", "idle") == "idle":
                        self._xt_refresh(kind)
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(x["pill"], "Check failed", "error")
                QTimer.singleShot(3000, _back)
            elif latest == current:
                self._set_pill(x["pill"], "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                setattr(self, f"_{kind}_stage", "update")
                self._set_pill(x["pill"], f"→ {latest[:10]}", "warn")
                self._xt_role(kind, "install")
        except RuntimeError:
            return

    def _xt_installed(self, kind: str):
        ensure_tool_licenses()          # its license into licenses/
        try:
            self._xt(kind)["btn"].setEnabled(True)
            self._xt_refresh(kind)
        except RuntimeError:
            return

    def _xt_failed(self, kind: str, msg: str):
        try:
            x = self._xt(kind)
            x["btn"].setEnabled(True)
            self._set_pill(x["pill"], "Failed", "error")
            NAGOMessageBox.warning(self, f"{x['name']} Install Failed", msg)
        except RuntimeError:
            return

    def _on_gog_open_login(self):
        """Open GOG's OAuth page in the user's browser, then watch the clipboard.

        A loopback redirect is impossible here — redirect_uri is registered
        against Galaxy's OAuth client and cannot be changed — and NAGO has no
        embedded browser, so the code cannot be captured automatically. Every
        other Linux GOG client (Heroic, Lutris, Minigalaxy) solves this by
        being the browser; NAGO watches the clipboard instead, which removes
        the paste step without taking on a browser engine.
        """
        QDesktopServices.openUrl(QUrl(GOG_LOGIN_URL))
        self._arm_gog_clipboard()
        self._gog_status(
            "Watching clipboard…",
            "Log in, then copy the whole address bar — NAGO picks it up "
            "automatically. Already signed in? The page may flash past; copy "
            "it anyway. Watching the clipboard for 2 minutes."
        )
        self._gog_code_input.setFocus()

    def _arm_gog_clipboard(self):
        """Listen for a GOG redirect URL on the clipboard.

        Deliberately narrow: armed only by the Get code button, disarmed on
        success, on failure, on leaving the tab, and after two minutes (roughly
        an authorization code's own lifetime). Only GOG_REDIRECT_RE matches are
        acted on; anything else is discarded without being stored or logged.
        """
        self._disarm_gog_clipboard()
        cb = QApplication.clipboard()
        if cb is None:
            return
        cb.dataChanged.connect(self._on_gog_clipboard_changed)
        self._gog_clip_armed = True
        self._gog_clip_timer = QTimer(self)
        self._gog_clip_timer.setSingleShot(True)
        self._gog_clip_timer.timeout.connect(self._on_gog_clip_timeout)
        self._gog_clip_timer.start(120_000)

    def _disarm_gog_clipboard(self):
        if getattr(self, "_gog_clip_armed", False):
            cb = QApplication.clipboard()
            if cb is not None:
                try:
                    cb.dataChanged.disconnect(self._on_gog_clipboard_changed)
                except (TypeError, RuntimeError):
                    pass
        self._gog_clip_armed = False
        t = getattr(self, "_gog_clip_timer", None)
        if t is not None:
            t.stop()

    def _on_gog_clip_timeout(self):
        self._disarm_gog_clipboard()
        try:
            if not gog_is_logged_in():
                self._gog_status(
                    "Stopped watching.",
                    "Stopped watching the clipboard. Paste the URL in the "
                    "field, or press the globe button again to reopen the "
                    "login page and restart the 2-minute watch.")
        except RuntimeError:
            pass

    def _on_gog_clipboard_changed(self):
        try:
            cb = QApplication.clipboard()
            text = cb.text() if cb is not None else ""
        except RuntimeError:
            return
        m = GOG_REDIRECT_RE.search(text or "")
        if not m:
            return   # not a GOG redirect — ignored, not retained
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setText(m.group(1))
            self._on_gog_submit_code()
        except RuntimeError:
            return

    def _on_gog_submit_code(self):
        code = gog_extract_code(self._gog_code_input.text())
        if not code:
            self._gog_status(
                "Not a GOG code.",
                "That doesn't look like a GOG redirect URL or code.")
            return
        self._gog_code_input.setEnabled(False)
        self._gog_submit_btn.setEnabled(False)
        self._gog_status("Exchanging code with GOG…")
        self._gog_worker = GOGLoginWorker(code)
        self._gog_worker.finished_ok.connect(self._on_gog_login_ok)
        self._gog_worker.failed.connect(self._on_gog_login_failed)
        self._gog_worker.finished.connect(self._gog_worker.deleteLater)
        _w = self._gog_worker
        _w.finished.connect(
            lambda w=_w: self._gog_worker is w
            and setattr(self, "_gog_worker", None))
        self._gog_worker.start()

    def _on_gog_login_ok(self):
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setEnabled(True)
            self._gog_submit_btn.setEnabled(True)
            self._gog_code_input.clear()   # code is spent; never keep it around
            self._refresh_gog_login_state()
        except RuntimeError:
            return

    def _on_gog_login_failed(self, msg: str):
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setEnabled(True)
            self._gog_submit_btn.setEnabled(True)
            self._gog_code_input.clear()   # codes are single-use; a retry needs a new one
            self._gog_status("Sign-in failed.",
                             msg + " Get a fresh code and try again.")
        except RuntimeError:
            return

    def _on_gog_logout(self):
        if NAGOMessageBox.question(
            self, "Sign Out of GOG",
            "Remove NAGO's stored GOG credentials?\n\n"
            "This does not revoke access on GOG's side — do that from your "
            "GOG account page if you need to."
        ) != QMessageBox.StandardButton.Yes:
            return
        gog_logout()
        self._refresh_gog_login_state()

    def _on_lud_btn(self):
        role = getattr(self, "_lud_btn_role", "install")
        if role == "check":
            self._check_ludusavi_latest(get_ludusavi_version())
        else:
            self._install_ludusavi()

    def _check_ludusavi_latest(self, version: str):
        """Background GitHub latest-release check for ludusavi — button only."""
        if hasattr(self, "_lud_revert_timer"):
            self._lud_revert_timer.stop()
        old = getattr(self, "_lud_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._lud_install_btn.setEnabled(False)
        self._set_pill(self._lud_ver_pill, "checking…", "pending")
        self._lud_check_current = version
        self._refresh_ludusavi_db_quietly()
        self._lud_check_worker = LudusaviLatestVersionWorker()
        self._lud_check_worker.got_version.connect(self._on_ludusavi_version_check)
        self._lud_check_worker.finished.connect(self._lud_check_worker.deleteLater)
        # Identity-guarded clear — see _check_umu_latest for the race.
        _w = self._lud_check_worker
        _w.finished.connect(
            lambda w=_w: self._lud_check_worker is w
            and setattr(self, "_lud_check_worker", None))
        self._lud_check_worker.start()

    def _on_ludusavi_version_check(self, latest: str):
        # Mirrors _on_umu_version_check: bail out gracefully if the widget was
        # destroyed while the worker's blocking HTTP GET was still running
        # (app quit mid-check). The umu path had this guard; this one didn't,
        # so the unguarded setEnabled() below could raise on shutdown.
        try:
            current = getattr(self, "_lud_check_current", "")
            self._on_latest_ludusavi_version(current, latest)
        except RuntimeError:
            return

    def _on_latest_ludusavi_version(self, current: str, latest: str):
        self._lud_install_btn.setEnabled(True)
        if not latest:
            self._set_pill(self._lud_ver_pill, "Check failed", "error")
            self._lud_revert_after(lambda: self._set_pill(
                self._lud_ver_pill, current or "…", "ok"))
            return
        cur_clean = (current or "").lstrip("v").strip()
        lat_clean = latest.lstrip("v").strip()
        try:
            if cur_clean == lat_clean:
                self._set_pill(self._lud_ver_pill, "Up to date", "ok")
                self._lud_revert_after(lambda: self._set_pill(
                    self._lud_ver_pill, current or "…", "ok"))
            else:
                self._lud_stage = "update"
                self._set_pill(self._lud_ver_pill, f"{current} → {latest}", "warn")
                self._set_lud_btn_role("install")
        except RuntimeError:
            pass

    def _lud_revert_after(self, fn, ms: int = 3000):
        if not hasattr(self, "_lud_revert_timer"):
            self._lud_revert_timer = QTimer(self)
            self._lud_revert_timer.setSingleShot(True)
        try:
            self._lud_revert_timer.timeout.disconnect()
        except Exception:
            pass
        self._lud_revert_timer.timeout.connect(fn)
        self._lud_revert_timer.start(ms)

    def _install_ludusavi(self):
        self._lud_install_btn.setEnabled(False)
        self._set_pill(self._lud_ver_pill, "…", "pending")

        self._lud_worker = LudusaviInstallWorker()
        self._lud_worker.progress.connect(
            lambda msg: self._lud_ver_pill.setText(msg)
        )
        self._lud_worker.finished_ok.connect(self._on_ludusavi_installed)
        self._lud_worker.failed.connect(self._on_ludusavi_install_failed)
        self._lud_worker.finished.connect(self._lud_worker.deleteLater)
        self._lud_worker.start()

    def _on_ludusavi_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        _invalidate_ludusavi_version_cache()
        self.config = load_config()
        self._refresh_ludusavi_status()
        self._lud_install_btn.clearFocus()

    def _on_ludusavi_install_failed(self, error: str):
        _invalidate_ludusavi_version_cache()
        self._refresh_ludusavi_status()
        self._lud_install_btn.clearFocus()
        NAGOMessageBox.warning(self, "Install Failed",
                            f"Couldn't download Ludusavi.\n\n{error}")

    def _refresh_ludusavi_db_quietly(self):
        """Check also refreshes the game-save database (it replaced the
        Update database button). Silent: ludusavi skips the download when
        nothing changed, and a failure only means the current data stays."""
        if getattr(self, "_lud_db_quiet", None) is not None:
            return
        w = LudusaviManifestUpdateWorker()
        self._lud_db_quiet = w

        def _ok(_status):
            manifest_checked_now()

        def _done():
            self._lud_db_quiet = None
        w.finished_ok.connect(_ok)
        w.failed.connect(lambda e: _NAGOLog.session(f"[ludusavi] manifest refresh failed: {e}"))
        w.finished.connect(_done)
        w.finished.connect(w.deleteLater)
        w.start()
