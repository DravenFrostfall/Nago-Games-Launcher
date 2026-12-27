"""Section layouts and shared row styling for the persistent Settings window."""

from PyQt6.QtCore import QSize, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton, QScrollBar, QSizePolicy, QVBoxLayout,
    QWidget,
)

from ..theme import _t
from ..icons import ON_ACCENT, ph_icon
from ..widgets_base import _ElideLabel
from ..widgets import (
    _tight_btn, NAGOChoiceBar, section_divider, section_page, section_title,
)
from .. import tooltips as tips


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
        b.setIcon(ph_icon(icon, 18, ON_ACCENT if primary else None))
    _tight_btn(b, 32)
    if slot is not None:
        b.clicked.connect(slot)
    return b


class ToolActionButton(QPushButton):
    """Keep the label, icon and emphasis in sync with the installer action."""

    def __init__(self):
        super().__init__()
        self.setIconSize(QSize(16, 16))
        _tight_btn(self, 32)

    def setToolTip(self, tip):
        super().setToolTip(tip)
        # Installer roles use the action as the first word of the tooltip.
        action = "Update" if tip == tips.INSTALL_UPDATE else tip.split()[0] if tip else "Install"
        self.setText(action)
        role = "primary" if action == "Update" else "secondary"
        if self.objectName() != role:
            self.setObjectName(role)
            self.style().unpolish(self)
            self.style().polish(self)
        self.refresh_icon()

    def refresh_icon(self):
        icon = "arrows-clockwise" if self.text().strip() == "Check" else "upload-simple"
        self.setIcon(ph_icon(icon, 16, ON_ACCENT if self.objectName() == "primary" else None))


class SettingsLayout:
    def _rowlbl(self, text, w=104):
        l = QLabel(text)
        l.setFixedWidth(w)

        def _st(l=l):
            l.setStyleSheet(f"font-size: 14px; color: {_t('#e4e4e7', '#27272a')};"
                            " background: transparent;")
        _st()
        self._v2_restylers.append(_st)
        return l

    def _row(self, label, *widgets):
        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        if label:
            h.addWidget(self._rowlbl(label))
        for w in widgets:
            if w is None:
                h.addStretch(1)
            elif isinstance(w, QLayout):
                h.addLayout(w, 1)
            else:
                h.addWidget(w)
        return box

    def _general_page(self):
        # ── General ──────────────────────────────────────────────────────────
        pg, v = section_page()
        v.addWidget(section_title("Appearance"))
        self._theme_bar = NAGOChoiceBar(("Dark", "Light", "Midnight", "Paper"))
        self._theme_bar.setFixedWidth(365)  # same right edge as the accent swatches
        self._theme_dark = self._theme_bar.button(0)
        self._theme_light = self._theme_bar.button(1)
        self._theme_midnight = self._theme_bar.button(2)
        self._theme_paper = self._theme_bar.button(3)
        self._set_theme(self.config)
        self._theme_bar.changed.connect(lambda _: self._preview_timer.start())
        v.addWidget(self._row("Theme", self._theme_bar, None))

        _sw = QHBoxLayout()
        _sw.setSpacing(7)
        for _hex, _sb in self._accent_btns:
            _sw.addWidget(_sb)
        _sw.addStretch(1)
        v.addWidget(self._row("Accent", _sw))

        _cs = QHBoxLayout()
        _cs.setSpacing(10)
        _cs.addWidget(self._card_size_slider, 1)
        _cs.addWidget(self._card_size_val)
        v.addWidget(self._row("Card size", _cs))
        v.addWidget(section_divider())

        v.addWidget(section_title("Library"))
        self._show_play_btn_chk.setSwitch("", label="Play button")
        self._show_rating_chk.setSwitch("", label="Rating")
        self._smooth_scroll_chk.setSwitch("", label="Smooth scroll")
        self._hover_details_chk.setSwitch("", label="Card details")
        self._controllers_off_chk.setSwitch("", label="Controller off on exit")
        lib = QGridLayout()
        lib.setSpacing(12)
        for _i, _c in enumerate((self._show_play_btn_chk, self._show_rating_chk, self._hover_details_chk)):
            lib.setColumnStretch(_i, 1)
            lib.addWidget(_c, 0, _i)
        lib.addWidget(self._smooth_scroll_chk, 1, 0)
        lib.addWidget(self._controllers_off_chk, 1, 1, 1, 2)
        v.addLayout(lib)
        v.addWidget(section_divider())

        v.addWidget(section_title("System tray"))
        self._tray_on_game_run.setSwitch("", label="Hide on launch")
        self._tray_on_close.setSwitch("", label="Close to tray")
        self._tray_show_on_exit.setSwitch("", label="Restore on exit")
        self._tray_menu_icons.setSwitch("")
        tray = QGridLayout()
        tray.setSpacing(12)
        tray.setColumnStretch(0, 1)
        tray.setColumnStretch(1, 1)
        tray.addWidget(self._tray_on_game_run, 0, 0)
        tray.addWidget(self._tray_show_on_exit, 0, 1)
        tray.addWidget(self._tray_on_close, 1, 0)
        tray.addWidget(self._tray_menu_icons, 1, 1)
        v.addLayout(tray)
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
        v.addWidget(self._row("SteamGridDB", self.key_input, self._sgdb_show_btn, _getkey))
        _sg_hint = QLabel("Covers, heroes and icons in Change art")
        _sg_hint.setObjectName("fieldHint")
        v.addWidget(_sg_hint)
        v.addStretch(1)
        return pg

    def _wine_page(self, pane):
        # ── Wine & Proton ────────────────────────────────────────────────────
        pg, v = section_page()
        v.addWidget(_head(section_title("Default Proton")))      # build count: in the dropdown
        v.addWidget(self.proton_selector)
        v.addWidget(section_divider())
        v.addWidget(_head(section_title("Wine prefixes")))      # the empty field shows the default path
        v.addWidget(self._row(None, self.prefix_path_input,
                         _btn("Browse…", self._browse_prefix_path)))
        v.addWidget(section_divider())
        # Shader cache | Program scaling | Protonfixes, side by side: one row, not three
        # sections, so the environment variables list keeps its height. The
        # hint lines live in the tooltips.
        self._pg_shader_cache_chk.setSwitch("", label="Per game")
        self._pg_shader_cache_chk.setToolTip(tips.SHADER_CACHE_PER_GAME)
        self._protonfixes_chk.setSwitch("", label="GOG and Epic")
        self._protonfixes_chk.setToolTip(tips.PROTONFIXES)
        _pair = QWidget()
        _ph = QHBoxLayout(_pair)
        _ph.setContentsMargins(0, 0, 0, 0)
        _ph.setSpacing(16)
        for _title, _w in (("Shader cache", self._pg_shader_cache_chk),
                           ("Program scaling", self._scale_combo),
                           ("Protonfixes", self._protonfixes_chk)):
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
        return pg

    def _tools_page(self):
        # ── Tools ────────────────────────────────────────────────────────────
        pg, v = section_page()

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        v.addLayout(grid)

        def tile(row, column, icon, name, desc, status, *controls, wide=False, tip=""):
            frame = QFrame()
            frame.setObjectName("toolTile")
            frame.setToolTip(f"{desc}.\n\n{tip}" if tip else f"{desc}.")
            grid.addWidget(frame, row, column, 1, 2 if wide else 1)
            body = QVBoxLayout(frame)
            body.setContentsMargins(8, 10, 8, 10)
            body.setSpacing(10)
            line = QHBoxLayout()
            line.setSpacing(6)
            body.addLayout(line)
            glyph = QLabel()
            glyph.setFixedSize(20, 20)
            line.addWidget(glyph)
            text = QVBoxLayout()
            text.setSpacing(2)
            text.addStretch()
            title = QLabel(name)
            title.setWordWrap(True)
            title.setMinimumWidth(110)  # Keep the same minimum text column on every tile.
            text.addWidget(title)
            status.setObjectName("toolStatus")
            status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            text.addWidget(status)
            text.addStretch()
            line.addLayout(text, 1)
            for control in controls:
                line.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)

            def restyle():
                glyph.setPixmap(ph_icon(icon, 20).pixmap(20, 20))
                title.setStyleSheet(f"font-size: 14px; font-weight: 600;"
                                    f" color: {_t('#f4f4f5', '#18181b')};")
                status.setStyleSheet(f"color: {_t('#adaeb8', '#62626d')};"
                                     " font-size: 13px; padding: 0;")
            restyle()
            self._v2_restylers.append(restyle)
            return frame

        tile(0, 0, "rocket-launch", "umu-launcher", "Runs every Windows game",
             self._umu_ver_pill, self._umu_install_btn)
        tile(0, 1, "wine", "Winetricks", "Runtimes and fonts for prefixes",
             self._wt_ver_pill, self._wt_install_btn)
        tile(1, 0, "floppy-disk", "Ludusavi", "Save backups",
             self._lud_ver_pill, self._lud_install_btn)
        self._nw_browse_btn = _btn("Browse…", self._browse_nwjs_path)
        self._nw_row = tile(1, 1, "hexagon", "NW.js", "RPG Maker MV/MZ without Proton",
                            self._nwjs_hint, self._nw_browse_btn)
        self._refresh_nwjs_hint()
        tile(2, 0, "sparkle", "OptiScaler", "Swaps DLSS, FSR and XeSS",
             self._opti_ver_pill, self._opti_channel_bar, self._opti_install_btn,
             wide=True, tip=tips.OPTI_TOOL)
        self._v2_restylers.append(self._opti_channel_bar.restyle)
        tile(3, 0, "flask", "OptiPatcher", "OptiScaler plugin: DLSS inputs without spoofing",
             self._patcher_ver_pill, self._patcher_install_btn, tip=tips.PATCHER_TOOL)
        tile(3, 1, "stack", "Ultimate ASI Loader", "Loads OptiScaler.asi in ASI mode",
             self._asi_ver_pill, self._asi_install_btn, tip=tips.ASI_TOOL)
        tile(4, 0, "palette", "ReShade", "Colour and sharpening effects in games",
             self._reshade_ver_pill, self._reshade_install_btn, wide=True, tip=tips.RESHADE_TOOL)
        # One line, showing only what the current step needs (_show_gog_step):
        # the sign-in link, then the paste box, then the player name. A second
        # line would make the whole window taller.
        self._gog_login_link = QLabel()
        self._gog_login_link.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse |
            Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        self._gog_login_link.setToolTip(tips.GOG_OPEN)
        # Route activation through the existing OAuth and clipboard flow.
        self._gog_login_link.linkActivated.connect(self._on_gog_open_login)
        self._gog_submit_btn.setText("Sign in")
        self._gog_submit_btn.setIcon(QIcon())
        self._gog_logout_btn.setText("  Sign out")
        self._gog_logout_btn.setIcon(ph_icon("sign-out", 18))
        for _b in (self._gog_submit_btn, self._gog_logout_btn):
            _b.setMinimumWidth(0)
            _b.setMaximumWidth(16777215)
            _tight_btn(_b, 32)
        self._gog_code_input.setFixedWidth(210)
        self._gog_code_input.setPlaceholderText("Paste the redirect URL")
        self.comet_username_input.setFixedWidth(168)    # leaves "Downloading 100%" its room
        self.comet_username_input.setPlaceholderText("Player name")
        comet = tile(5, 0, "shooting-star", "GOG comet", "GOG achievements, friends, lobbies",
                     self._comet_ver_pill, self._gog_login_link, self._gog_code_input,
                     self._gog_submit_btn, self.comet_username_input, self._gog_logout_btn,
                     self._comet_install_btn, wide=True)
        self._gog_note = _ElideLabel()     # one line; the rest of a long error on hover
        self._gog_note.setObjectName("fieldHint")
        self._gog_note.hide()
        comet.layout().addWidget(self._gog_note)
        self._refresh_comet_status()
        # Keep the action column still through Check → Update → Install.
        for button in (self._umu_install_btn, self._wt_install_btn, self._lud_install_btn,
                       self._comet_install_btn, self._opti_install_btn, self._patcher_install_btn,
                       self._asi_install_btn, self._reshade_install_btn, self._nw_browse_btn):
            button.setStyleSheet("padding: 0 4px; font-size: 13px;")
            button.setFixedWidth(76)
            if isinstance(button, ToolActionButton):
                self._v2_restylers.append(button.refresh_icon)
        for row in range(6):
            grid.setRowMinimumHeight(row, 72)
        v.addStretch(1)
        return pg
