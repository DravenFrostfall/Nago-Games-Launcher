"""Section layouts and shared row styling for the persistent Settings window."""

from PyQt6.QtCore import QSize, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton, QScrollBar, QSizePolicy, QVBoxLayout,
    QWidget,
)

from ..theme import _t
from ..icons import ph_icon
from ..widgets import (
    _tight_btn, _v2_segbar, seg_radios, section_divider, section_page, section_title,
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
        b.setIcon(ph_icon(icon, 18, "#ffffff" if primary else None))
    _tight_btn(b, 32)
    if slot is not None:
        b.clicked.connect(slot)
    return b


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
        v.addWidget(self._row("Theme", self._theme_bar, None))

        _sw = QHBoxLayout()
        _sw.setSpacing(6)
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
        return pg

    def _tools_page(self):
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

        def _tool_row(letter, name, desc, pill, *btns, status_below=False):
            """status_below: the status takes the description's line under
            the name, for a row whose extra control (OptiScaler's channel
            selector) leaves no room for it beside the buttons."""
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
            d = QLabel("" if status_below else desc)
            d.setObjectName("fieldHint")
            col.addWidget(n)
            if status_below:
                # Aligned: the status's 260 px cap would otherwise cap the
                # whole column, and with it the row's width.
                col.addWidget(pill, 0, Qt.AlignmentFlag.AlignLeft)
            else:
                col.addWidget(d)
            d.setVisible(bool(d.text()))
            h.addLayout(col, 1)
            pill.setMinimumWidth(0)
            pill.setMaximumWidth(260)
            pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            pill.setObjectName("toolStatus")
            pill.setAlignment((Qt.AlignmentFlag.AlignLeft if status_below else Qt.AlignmentFlag.AlignRight)
                              | Qt.AlignmentFlag.AlignVCenter)

            def _st_status(p_=pill):
                p_.setStyleSheet(f"color: {_t('#8a8a93', '#71717a')}; background: transparent;"
                                 " font-size: 13px; padding: 0;")
            _st_status()
            self._v2_restylers.append(_st_status)
            if not status_below:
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
                              self._opti_ver_pill, self._opti_channel_bar,
                              self._opti_install_btn, status_below=True)
        self._v2_restylers.append(self._opti_channel_bar.restyle)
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
        self._gog_signin_row = self._row(None, self._gog_open_btn, self._gog_code_input,
                                    self._gog_submit_btn)
        self._gog_signin_row.layout().setAlignment(Qt.AlignmentFlag.AlignLeft)
        _gbv.addWidget(self._gog_signin_row)
        self._gog_logout_btn.setSizePolicy(QSizePolicy.Policy.Maximum,
                                           QSizePolicy.Policy.Fixed)
        self.comet_username_input.setPlaceholderText("Your name in multiplayer")
        _gbv.addWidget(self._row("Player name", self.comet_username_input, self._gog_logout_btn))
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
        return pg
