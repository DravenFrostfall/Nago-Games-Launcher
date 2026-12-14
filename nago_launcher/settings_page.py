"""SettingsPage and its panel widgets."""

import os
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, QPoint, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QCursor, QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLayout,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QScrollBar, QSizePolicy, QSlider,
    QStackedWidget, QVBoxLayout, QWidget,
)

from .config import (
    CARD_WIDTH_MAX, CARD_WIDTH_MIN, DEFAULTS, browse_dir, clean_sgdb_key,
    get_setting, load_config, merge_save_config, prepare_prefix_location, remember_browse_dir,
)
from .licenses import ensure_tool_licenses
from .common import PREFIXES_PATH
from .logs import _NAGOLog
from .gog import (
    gog_extract_code, gog_is_logged_in, GOG_LOGIN_URL, gog_logout, GOG_REDIRECT_RE,
)
from .theme import _apply_stylesheet, _t, ACCENT_COLORS
from .icons import ph_icon
from .widgets_base import NAGOCheckBox, NAGOMessageBox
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
from .widgets import (
    _tight_btn, _v2_segbar, _v2_segbar_restyle, seg_radios, seg_radios_restyle,
    add_section, section_divider, section_page, section_pane, section_title,
)
from . import prefix  # live settings: read as prefix.NAME so changes are seen
from . import tooltips as tips


class SettingsPage(QWidget):
    config_saved = pyqtSignal(dict)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self._switches = {}
        self._build()

    _V2_TABS = (("gen",   "palette",        "General"),
                ("wine",  "cpu",            "Wine && Proton"),
                ("tools", "package",        "Tools"))

    def _build(self):
        self._build_general_controls()
        self._build_wine_controls()
        self._build_tool_controls()
        self._build_layout()

    def _setting_switch(self, key: str, label: str):
        """Use the same profile key at creation, Save and Revert."""
        switch = NAGOCheckBox(label)
        switch.setChecked(bool(get_setting(key, self.config)))
        self._switches[key] = switch
        return switch

    def _build_general_controls(self):
        self._accent_color = get_setting("accent_color", self.config)
        self._accent_btns = []
        for hex_color in ACCENT_COLORS:
            sb = QPushButton()
            sb.setFixedSize(24, 24)
            sb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            sb.clicked.connect(lambda checked, c=hex_color: self._pick_accent(c))
            self._accent_btns.append((hex_color, sb))
        self._refresh_swatch_borders()

        self._card_size_slider = QSlider(Qt.Orientation.Horizontal)
        self._card_size_slider.setRange(CARD_WIDTH_MIN, CARD_WIDTH_MAX)
        self._card_size_slider.setSingleStep(1)
        self._card_size_slider.setPageStep(10)
        self._card_size_slider.setValue(get_setting("card_width", self.config))
        self._card_size_slider.setTickPosition(QSlider.TickPosition.NoTicks)
        self._card_size_slider.setToolTip(tips.CARD_SIZE)
        self._card_size_val = QLabel(f"{self._card_size_slider.value()}px")
        self._card_size_val.setObjectName("cardSizeVal")
        self._card_size_val.setFixedWidth(42)

        def _update_card_size_label(v: int):
            self._card_size_val.setText(f"{v}px")
            accent = get_setting("accent_color", self.config)
            if v == DEFAULTS["card_width"]:
                self._card_size_val.setStyleSheet(f"color: {accent}; font-size: 12px; font-weight: 700;")
            else:
                self._card_size_val.setStyleSheet(f"color: {_t('#7e7e88', '#71717a')}; font-size: 12px; font-weight: 400;")
        self._card_size_slider.valueChanged.connect(_update_card_size_label)
        _update_card_size_label(self._card_size_slider.value())
        self._update_card_size_label = _update_card_size_label

        self._show_play_btn_chk = self._setting_switch("show_play_button", "Show play button")
        self._show_rating_chk = self._setting_switch("show_rating", "Show rating")
        self._show_play_btn_chk.setToolTip(tips.PLAY_BUTTON)
        self._show_rating_chk.setToolTip(tips.RATING)
        self._smooth_scroll_chk = self._setting_switch("smooth_scroll", "Smooth scrolling")
        self._hover_details_chk = self._setting_switch("card_hover_details", "Card details")
        self._hover_details_chk.setToolTip(tips.HOVER_DETAILS)
        self._smooth_scroll_chk.setToolTip(tips.SMOOTH_SCROLL)

        self._tray_on_game_run = self._setting_switch("tray_on_game_run", "Send to tray on launch")
        self._tray_on_close = self._setting_switch("tray_on_close", "Send to tray on close")
        self._tray_on_game_run.setToolTip(tips.TRAY_ON_LAUNCH)
        self._tray_show_on_exit = self._setting_switch("tray_show_on_exit", "Restore on exit")
        self._tray_show_on_exit.setToolTip(tips.TRAY_SHOW_ON_EXIT)
        self._tray_show_on_exit.setEnabled(self._tray_on_game_run.isChecked())
        self._tray_on_game_run.toggled.connect(self._tray_show_on_exit.setEnabled)
        self._tray_on_close.setToolTip(tips.TRAY_ON_CLOSE)

        self.key_input = QLineEdit(get_setting("sgdb_key", self.config))
        self.key_input.setObjectName("dlgInput")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)

    def _build_wine_controls(self):
        self.proton_selector = ProtonComboBox(get_setting("default_proton", self.config), horizontal=False, config=self.config)
        self.proton_selector.hint_lbl.hide()
        self.prefix_path_input = QLineEdit(get_setting("prefixes_path", self.config))
        self.prefix_path_input.setObjectName("dlgInput")
        self.prefix_path_input.setPlaceholderText(str(PREFIXES_PATH))
        self._pg_shader_cache_chk = self._setting_switch("per_game_shader_cache", "Per-game shader cache")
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

        self._build_env_grid()

    def _build_env_grid(self):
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
        env_scroll = self._v2_env_scroll = QScrollArea()
        env_scroll.setWidgetResizable(True)
        env_scroll.setWidget(self._env_rows_widget)
        env_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        env_scroll.setMinimumHeight(120)
        env_scroll.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        env_scroll.setFrameShape(QFrame.Shape.NoFrame)
        grid_outer.addWidget(env_scroll, 1)
        saved_pairs = list(parse_env_lines(get_setting("global_env", self.config)).items())
        if not saved_pairs:
            saved_pairs = [("", "")]
        for k, v in saved_pairs:
            self._add_env_row(k, v)

    def _build_tool_controls(self):
        def tool(slot):
            status = QLabel()
            status.setFixedHeight(20)
            button = QPushButton()
            button.setIcon(ph_icon("upload-simple", 20))
            button.clicked.connect(slot)
            return status, button

        self._umu_ver_pill, self._umu_install_btn = tool(self._on_umu_btn)
        self._wt_ver_pill, self._wt_install_btn = tool(self._install_winetricks)
        self._lud_ver_pill, self._lud_install_btn = tool(self._on_lud_btn)
        self._comet_ver_pill, self._comet_install_btn = tool(self._on_comet_btn)
        self._opti_ver_pill, self._opti_install_btn = tool(self._on_opti_btn)
        self._patcher_ver_pill, self._patcher_install_btn = tool(lambda: self._xt_btn("patcher"))
        self._asi_ver_pill, self._asi_install_btn = tool(lambda: self._xt_btn("asi"))

        self._umu_install_btn.setToolTip(tips.update("umu-launcher"))
        self._wt_install_btn.setToolTip(tips.update("Winetricks"))
        self._lud_install_btn.setToolTip(tips.install("Ludusavi"))
        self._comet_install_btn.setToolTip(tips.install("comet"))
        self._opti_install_btn.setToolTip(tips.install("OptiScaler"))
        self._opti_mgr_combo = NAGOComboBox()
        self._opti_mgr_combo.setObjectName("dlgCombo")
        self._opti_mgr_combo.addItem("By NAGO", userData="nago")
        self._opti_mgr_combo.addItem("By Proton", userData="proton")
        self._set_opti_manager(self.config)
        self._opti_mgr_combo.setFixedWidth(130)
        self._opti_mgr_combo.setToolTip(
            tips.OPTI_MANAGER)
        self._refresh_opti_status()
        self._xt_refresh("patcher")
        self._xt_refresh("asi")
        self._refresh_umu_status()
        self._refresh_winetricks_status()
        self._refresh_ludusavi_status()

        self._nwjs_path = get_setting("nwjs_path", self.config)
        self._nwjs_hint = QLabel()
        self.comet_username_input = QLineEdit(get_setting("comet_username", self.config))
        self.comet_username_input.setObjectName("dlgInput")
        self.comet_username_input.setToolTip(
            tips.COMET_USER)
        self._gog_code_input = QLineEdit()
        self._gog_code_input.setObjectName("dlgInput")
        self._gog_code_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._gog_code_input.returnPressed.connect(self._on_gog_submit_code)
        self._gog_open_btn = QPushButton("")
        self._gog_open_btn.setObjectName("secondary")
        self._gog_open_btn.setToolTip(
            tips.GOG_OPEN)
        self._gog_open_btn.clicked.connect(self._on_gog_open_login)
        self._gog_submit_btn = QPushButton("")
        self._gog_submit_btn.setObjectName("secondary")
        self._gog_submit_btn.setToolTip(tips.GOG_SUBMIT)
        self._gog_submit_btn.clicked.connect(self._on_gog_submit_code)
        self._gog_logout_btn = QPushButton("")
        self._gog_logout_btn.setObjectName("secondary")
        self._gog_logout_btn.setToolTip(tips.GOG_LOGOUT)
        self._gog_logout_btn.clicked.connect(self._on_gog_logout)

    def _build_layout(self):
        # Inline styles that bake a theme colour re-run from here on a live
        # theme switch (v2_restyle) — the page outlives the switch.
        self._v2_restylers = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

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
            for w in widgets:
                if w is None:
                    h.addStretch(1)
                elif isinstance(w, QLayout):
                    h.addLayout(w, 1)
                else:
                    h.addWidget(w)
            return box

        def _head(left, right=None):
            box = QWidget()
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8)
            h.addWidget(left)
            h.addStretch(1)
            if right is not None:
                h.addWidget(right, 0, Qt.AlignmentFlag.AlignVCenter)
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

        # ── Section bar + one pane ───────────────────────────────────────────
        self._v2_bar, nv = _v2_segbar()
        pane, pv = section_pane()
        self._v2_stack = QStackedWidget()
        pv.addWidget(self._v2_stack)
        outer.addWidget(self._v2_bar, 0)
        outer.addWidget(pane, 1)
        self._v2_nav, self._v2_pages = {}, {}
        self._v2_cur = ""

        def _add(key, icon, label, page):
            self._v2_nav[key], self._v2_pages[key] = add_section(
                nv, self._v2_stack, icon, label, page, lambda: self._v2_go(key))

        # ── General ──────────────────────────────────────────────────────────
        pg, v = section_page()
        v.addWidget(section_title("Appearance"))
        self._theme_bar, _tb = _v2_segbar()
        self._theme_bar.setFixedWidth(200)
        self._theme_dark = QPushButton("Dark")
        self._theme_light = QPushButton("Light")
        for _b in (self._theme_dark, self._theme_light):
            _b.setAutoExclusive(True)
            _b.setCheckable(True)
            _b.setFixedHeight(28)
            _b.setCursor(Qt.CursorShape.PointingHandCursor)
            _tb.addWidget(_b, 1)
        self._set_theme(self.config)
        seg_radios((self._theme_dark, self._theme_light))
        v.addWidget(_row("Theme", self._theme_bar, None))

        _sw = QHBoxLayout()
        _sw.setSpacing(6)
        for _hex, _sb in self._accent_btns:
            _sw.addWidget(_sb)
        _sw.addStretch(1)
        v.addWidget(_row("Accent", _sw))

        _cs = QHBoxLayout()
        _cs.setSpacing(10)
        _cs.addWidget(self._card_size_slider, 1)
        _cs.addWidget(self._card_size_val)
        v.addWidget(_row("Card size", _cs))
        v.addWidget(section_divider())

        v.addWidget(section_title("Library"))
        self._show_play_btn_chk.setSwitch("", label="Play button")
        self._show_rating_chk.setSwitch("", label="Rating")
        self._smooth_scroll_chk.setSwitch("", label="Smooth scroll")
        _g1 = QHBoxLayout()
        _g1.setSpacing(12)
        for _c in (self._show_play_btn_chk, self._show_rating_chk, self._hover_details_chk):
            _g1.addWidget(_c, 1)
        v.addLayout(_g1)
        # Second row on the same three columns (empty slots keep it aligned
        # with the row above).
        self._hover_details_chk.setSwitch("", label="Card details")
        _g1b = QHBoxLayout()
        _g1b.setSpacing(12)
        _g1b.addWidget(self._smooth_scroll_chk, 1)
        _g1b.addWidget(QWidget(), 1)
        _g1b.addWidget(QWidget(), 1)
        v.addLayout(_g1b)
        v.addWidget(section_divider())

        v.addWidget(section_title("System tray"))
        self._tray_on_game_run.setSwitch("", label="Hide on launch")
        self._tray_on_close.setSwitch("", label="Close to tray")
        self._tray_show_on_exit.setSwitch("", label="Restore on exit")
        _g2 = QHBoxLayout()
        _g2.setSpacing(12)
        _g2.addWidget(self._tray_on_game_run, 1)
        _g2.addWidget(self._tray_show_on_exit, 1)
        _g2.addWidget(self._tray_on_close, 1)
        v.addLayout(_g2)
        v.addWidget(section_divider())

        # Cover art: the SteamGridDB key (art is all it's for).
        v.addWidget(section_title("Cover art"))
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
        pg, v = section_page()
        v.addWidget(_head(section_title("Default Proton")))      # build count: in the dropdown
        v.addWidget(self.proton_selector)
        v.addWidget(section_divider())
        v.addWidget(_head(section_title("Wine prefixes")))      # the empty field shows the default path
        v.addWidget(_row(None, self.prefix_path_input,
                         _btn("Browse…", self._browse_prefix_path)))
        v.addWidget(section_divider())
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
            _cv.addWidget(section_title(_title))
            _cv.addWidget(_w, 0, Qt.AlignmentFlag.AlignLeft)
            _ph.addWidget(_col, 1)
        v.addWidget(_pair)
        v.addWidget(section_divider())
        v.addWidget(_head(section_title("Environment variables")))
        v.addWidget(self._global_env_grid)
        # Let the grid's own card-coloured background (QWidget#envGrid) show
        # through the list. The scroll area's viewport otherwise paints the
        # window colour, which is within a shade of the fields' fill — the
        # fields all but vanished into it.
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
        pg, v = section_page()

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
            pill.setMinimumWidth(0)
            pill.setMaximumWidth(260)
            pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            pill.setObjectName("toolStatus")
            pill.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            def _st_status(p_=pill):
                p_.setStyleSheet(f"color: {_t('#8a8a93', '#71717a')}; background: transparent;"
                                 " font-size: 13px; padding: 0;")
            _st_status()
            self._v2_restylers.append(_st_status)
            h.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
            for b in btns:
                h.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
            return box

        v.addWidget(_tool_row("u", "umu-launcher", "Runs every Windows game",
                              self._umu_ver_pill, self._umu_install_btn))
        v.addWidget(section_divider())
        v.addWidget(_tool_row("W", "Winetricks", "Runtimes and fonts for prefixes",
                              self._wt_ver_pill, self._wt_install_btn))
        v.addWidget(section_divider())
        # No "Update database" button: Check refreshes the database too, and
        # backups refresh it themselves once a week (backup_engine._ensure_manifest).
        v.addWidget(_tool_row("L", "Ludusavi", "Save backups",
                              self._lud_ver_pill, self._lud_install_btn))
        v.addWidget(section_divider())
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
        v.addWidget(section_divider())
        self._nw_browse_btn = _btn("Browse…", self._browse_nwjs_path)
        self._nw_row = _tool_row("nw", "NW.js", "RPG Maker MV/MZ without Proton",
                                 self._nwjs_hint, self._nw_browse_btn)
        v.addWidget(self._nw_row)
        self._refresh_nwjs_hint()
        v.addWidget(section_divider())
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
        self._refresh_comet_status()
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

    def _set_pill(self, pill: QLabel, text: str, state: str):
        """Set a status pill's text + pillState and force a style repolish.
        Centralizes the setText/setProperty/unpolish/polish/setFixedHeight
        incantation that was duplicated across every status refresher."""
        pill.setText(text)
        pill.setProperty("pillState", state)
        pill.style().unpolish(pill)
        pill.style().polish(pill)
        pill.setFixedHeight(20)
        pill.updateGeometry()

    def _refresh_swatch_borders(self):
        """Re-apply the accent swatch selection rings. The ring color depends on
        the active theme, so this must run after a theme switch — otherwise the
        selected swatch keeps a stale (e.g. white-on-light) border."""
        sel_brd = "#18181b" if get_setting("theme", self.config) == "light" else "#ffffff"
        for hex_color, btn in self._accent_btns:
            selected = (hex_color == self._accent_color)
            btn.setStyleSheet(
                f"background:{hex_color}; border-radius:5px; border:2px solid "
                f"{sel_brd if selected else 'transparent'};"
            )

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
        # Flag managed keys while typing because launch preparation ignores them.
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
        # Keep explicit references. Qt's recursive findChildren order can change when a
        # row gains another field.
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

    def _set_theme(self, cfg):
        button = self._theme_light if get_setting("theme", cfg) == "light" else self._theme_dark
        button.setChecked(True)

    def _set_opti_manager(self, cfg):
        self._opti_mgr_combo.setCurrentIndex(1 if get_setting("optiscaler_manager", cfg) == "proton" else 0)

    def revert(self):
        """Reset all fields to the last saved config values. Called when navigating
        away from Settings without saving."""
        cfg = self.config

        # Cancel the pending preview before it can reapply a discarded accent.
        if hasattr(self, "_accent_timer"):
            self._accent_timer.stop()

        self.key_input.setText(get_setting("sgdb_key", cfg))
        self.comet_username_input.setText(get_setting("comet_username", cfg))
        self._nwjs_path = get_setting("nwjs_path", cfg)
        self._refresh_nwjs_hint()

        # Proton selector
        self.proton_selector._set_current(get_setting("default_proton", cfg))

        # Prefix path
        self.prefix_path_input.setText(get_setting("prefixes_path", cfg))

        # Card size slider
        self._card_size_slider.setValue(get_setting("card_width", cfg))

        # Global env grid — clear all rows and rebuild from saved config
        for i in reversed(range(self._env_rows_layout.count())):
            w = self._env_rows_layout.itemAt(i).widget()
            if w is not None and w is not self._env_add_row:
                self._env_rows_layout.removeWidget(w)
                w.hide()
                w.deleteLater()
        pairs = list(parse_env_lines(get_setting("global_env", cfg)).items())
        if not pairs:
            pairs = [("", "")]
        for k, v in pairs:
            self._add_env_row(k, v)

        # Accent color
        saved_accent = get_setting("accent_color", cfg)
        live_accent  = self._accent_color          # capture before overwrite
        self._accent_color = saved_accent
        self._refresh_swatch_borders()
        # Only reparse the stylesheet if the live preview actually differed from saved
        if live_accent != saved_accent:
            _apply_stylesheet(QApplication.instance(), {**cfg, "accent_color": saved_accent})

        for key, switch in self._switches.items():
            switch.setChecked(bool(get_setting(key, cfg)))
        self._set_scale_combo(cfg)
        self._set_opti_manager(cfg)
        self._set_theme(cfg)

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

    def _save(self):
        self._last_save_ok = False
        try:
            prefix_path = prepare_prefix_location(self.prefix_path_input.text())
        except ValueError as exc:
            NAGOMessageBox.warning(self, "Invalid Prefixes Location", str(exc))
            self._v2_go("wine")
            self.prefix_path_input.setFocus()
            self.prefix_path_input.selectAll()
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
        # The Steam API key has no editor here. Preserve it via the merge.
        owned = {
            **{key: switch.isChecked() for key, switch in self._switches.items()},
            "sgdb_key":         clean_sgdb_key(self.key_input.text()),
            "default_proton":   self.proton_selector.selected_path(),
            "prefixes_path":    prefix_path,
            "global_env":       self._collect_global_env(),
            "accent_color":     self._accent_color,
            "card_width":       self._card_size_slider.value(),
            "theme":            "light" if self._theme_light.isChecked() else "dark",
            "prefix_scale":     self._scale_combo.currentData() or DEFAULTS["prefix_scale"],
            "comet_username":   self.comet_username_input.text().strip(),
            "nwjs_path":        self._nwjs_path_for_save(),
            "optiscaler_manager": self._opti_mgr_combo.currentData() or DEFAULTS["optiscaler_manager"],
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
        i = self._scale_combo.findData(str(get_setting("prefix_scale", cfg)))
        self._scale_combo.setCurrentIndex(i if i != -1 else 0)

    def _browse_prefix_path(self):
        start = self.prefix_path_input.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "Select Prefixes Folder", start)
        if path:
            self.prefix_path_input.setText(path)

    def _nwjs_path_for_save(self) -> str:
        """Recheck the executable bit in case the runtime has been replaced."""
        _p = self._nwjs_path.strip()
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
        _cur = self._nwjs_path.strip()
        start = (str(Path(_cur).parent) if _cur
                 else browse_dir())
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select the NW.js runtime — the file named "nw"', start)
        if path:
            # Not for a file the pill is about to call wrong (nw.exe, a .pak…):
            # picking the wrong file shouldn't change its permissions.
            if not self._nwjs_path_problem(path):
                self._ensure_nwjs_executable(path)
            self._nwjs_path = path
            self._refresh_nwjs_hint()
            remember_browse_dir(self.config, path)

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
        """Update the visible status and path without running the binary."""
        _p = self._nwjs_path.strip()
        self._nw_row.setToolTip(_p or tips.NWJS_PICK)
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
        network check — that only happens on a button press."""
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
        Fired only by the check button (never on Settings open)."""
        # Cancel any pending 'up to date'/'failed' revert so it can't clobber
        # this fresh check's pill/state mid-flight.
        if hasattr(self, "_umu_revert_timer"):
            self._umu_revert_timer.stop()
        # Cancel any in-flight previous check. DON'T wait() — the worker's
        # run() is a blocking HTTP GET with no event loop, so wait() would
        # freeze the GUI thread. Disconnect + orphan; finished→deleteLater
        # owns its lifetime.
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
        # Show the result briefly even if the installed version is current.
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
        happens only on a button press, mirroring umu."""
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
        self._gog_signin_row.setVisible(not logged_in)
        if logged_in:
            name = self.comet_username_input.text().strip()
            self._gog_status(f"Signed in as {name}." if name else "Signed in.")
        else:
            self._gog_status("Not signed in.")

    def _gog_status(self, text: str, full: str = ""):
        """Show transient progress or errors in the visible GOG note."""
        try:
            if text.startswith("Signed in") or text == "Not signed in.":
                self._sync_gog_block(getattr(self, "_comet_ready", True))
            else:
                self._gog_note.setText(full or text)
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
            # Restore the version label after the transient status expires.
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
