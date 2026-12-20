"""Add Game and Add Tool navigation, source fields and import selection."""

from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QIcon
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QSizePolicy,
    QTextEdit, QVBoxLayout, QWidget,
)

from ..common import _util, UTIL_NOUN
from .. import editor_data
from ..theme import _current_theme, _t, _tint
from ..icons import ph_icon, store_icon
from ..proton import _COMBO_DETAIL_ROLE
from ..launcher_import import LAUNCHER_LABELS
from ..widgets_base import NAGOCheckBox
from ..combos import _AdaptiveStack, NAGOComboBox
from ..widgets import (
    section_divider, section_page, section_pane, section_scroll, section_title, _HeroBanner,
    _ImportListDelegate, _SegTab, _tight_btn, _v2_segbar, NAGOChoiceBar,
)
from .. import tooltips as tips


class AddGameLayout:
    def _build_add_sources(self, cur):
        # Which runner the Add flow is on: 0 Native, 1 Proton, 2 Import.
        # _exe_browse_is_install_mode reads it; the runner pills and
        # _on_type_change write it.
        self._add_runner_page = 0
        self._proton_install_mode = "browse"

        # ── Row 2: input / combo stack (with hint label per page) ────
        # Each page contains its input row + its own hint label so the
        # hint is always adjacent to its field. No separate hint row in
        # sv means _inst_options_row appears directly below with no gap.
        self._row2_stack = _AdaptiveStack()
        self._row2_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._row2_stack.currentChanged.connect(
            lambda _: self._row2_stack.updateGeometry()
        )

        # Page 0 — exe input + Browse + hint (Native + Proton)
        _r2_exe = QWidget()
        _r2_exe_v = QVBoxLayout(_r2_exe)
        _r2_exe_v.setContentsMargins(0, 0, 0, 0)
        _r2_exe_v.setSpacing(4)
        _r2_exe_row = QHBoxLayout()
        _r2_exe_row.setContentsMargins(0, 0, 0, 0)
        _r2_exe_row.setSpacing(8)
        self.exe_input = QLineEdit("")
        self.exe_input.setObjectName("dlgInput")
        self.exe_input.setPlaceholderText(f"Path to {self._noun} executable")
        self._exe_browse_btn = QPushButton("Browse…")
        self._exe_browse_btn.setObjectName("secondary")
        _tight_btn(self._exe_browse_btn, 32)
        self._exe_browse_btn.clicked.connect(self._on_exe_browse_btn_clicked)
        # Label + field + the Browse/Run-installer button underneath, so
        # the path gets the full width (same pattern as Edit).
        _r2_exe_v.setSpacing(8)
        _exe_lbl = QLabel(f"{self._noun.capitalize()} executable")
        _exe_lbl.setObjectName("fieldHintSm")
        _r2_exe_v.addWidget(_exe_lbl)
        _r2_exe_v.addWidget(self.exe_input)
        _r2_exe_row.addWidget(self._exe_browse_btn)
        _r2_exe_row.addStretch(1)
        _r2_exe_v.addLayout(_r2_exe_row)
        self.exe_hint = QLabel("")
        self.exe_hint.setObjectName("fieldHint")
        self.exe_hint.setVisible(False)
        _r2_install_widget = QWidget()
        _r2_install_v = QVBoxLayout(_r2_install_widget)
        _r2_install_v.setContentsMargins(0, 4, 0, 0)
        _r2_install_v.setSpacing(8)
        _r2_install_row = QHBoxLayout()
        _r2_install_row.setContentsMargins(0, 0, 0, 0)
        _r2_install_row.setSpacing(8)
        self._install_dir_input = QLineEdit("")
        self._install_dir_input.setObjectName("dlgInput")
        self._install_dir_input.setPlaceholderText("Fills in from the executable")
        self._install_dir_browse_btn = QPushButton("Browse…")
        self._install_dir_browse_btn.setObjectName("secondary")
        _tight_btn(self._install_dir_browse_btn, 32)
        self._install_dir_browse_btn.clicked.connect(self._browse_install_dir)
        # The label lives INSIDE the widget whose visibility Install mode
        # and tool mode toggle, so it hides with its field.
        _inst_lbl = QLabel("Install folder")
        _inst_lbl.setObjectName("fieldHintSm")
        _r2_install_v.addWidget(_inst_lbl)
        _r2_install_v.addWidget(self._install_dir_input)
        _r2_install_row.addWidget(self._install_dir_browse_btn)
        _r2_install_row.addStretch(1)
        _r2_install_v.addLayout(_r2_install_row)
        _r2_exe_v.addWidget(_r2_install_widget)
        self._install_dir_widget = _r2_install_widget
        # The Add layout slots the found / not-found hint in here.
        self._exe_card_layout = _r2_exe_v
        # Wine Prefix dropdown — tools only, replaces the install-folder
        # row above (nothing reads install_dir for a tool). Visible in
        # BOTH Browse and Install sub-modes, unlike install_dir which
        # only shows in Browse — see _sync_exe_browse_btn_state. Gated
        # on tool mode at the CALL itself (not just visibility) since
        # populating it runs several DB queries — no reason to pay that
        # cost on every plain Add Game, by far the more common flow.
        self._prefix_dropdown_widget = None
        if self._entity == "tool":
            _pfx_box = QWidget()
            _pfx_v = QVBoxLayout(_pfx_box)
            _pfx_v.setContentsMargins(0, 4, 0, 0)
            _pfx_v.setSpacing(6)
            _pfx_lbl = QLabel("Wine prefix")
            _pfx_lbl.setObjectName("fieldHintSm")
            _pfx_v.addWidget(_pfx_lbl)
            _pfx_v.addWidget(self._build_prefix_dropdown_widget())
            _r2_exe_v.addWidget(_pfx_box)
            self._prefix_dropdown_widget = _pfx_box
            self._install_dir_widget.setVisible(False)
        self._row2_stack.addWidget(_r2_exe)   # index 0

        # Page 1 — Steam combo + Rescan + hint
        _r2_steam = QWidget()
        _r2_steam_v = QVBoxLayout(_r2_steam)
        _r2_steam_v.setContentsMargins(0, 0, 0, 0)
        _r2_steam_v.setSpacing(4)
        _r2_steam_row = QHBoxLayout()
        _r2_steam_row.setContentsMargins(0, 0, 0, 0)
        _r2_steam_row.setSpacing(8)
        self.steam_combo = NAGOComboBox()
        self.steam_combo.setObjectName("dlgCombo")
        self.steam_combo.currentIndexChanged.connect(self._on_steam_game_picked)
        _r2_steam_row.addWidget(self.steam_combo, 1)
        self._steam_rescan_btn = QPushButton("↺  Rescan")
        self._steam_rescan_btn.setObjectName("secondary")
        self._steam_rescan_btn.clicked.connect(self._rescan_steam)
        _r2_steam_row.addWidget(self._steam_rescan_btn)
        _r2_steam_v.addLayout(_r2_steam_row)
        self.steam_hint = QLabel("")
        self.steam_hint.setObjectName("fieldHint")
        _r2_steam_v.addWidget(self.steam_hint)
        self._row2_stack.addWidget(_r2_steam)   # index 1

        # Page 2 — GOG combo + Rescan + hint
        _r2_gog = QWidget()
        _r2_gog_v = QVBoxLayout(_r2_gog)
        _r2_gog_v.setContentsMargins(0, 0, 0, 0)
        _r2_gog_v.setSpacing(4)
        _r2_gog_row = QHBoxLayout()
        _r2_gog_row.setContentsMargins(0, 0, 0, 0)
        _r2_gog_row.setSpacing(8)
        self.gog_combo = NAGOComboBox()
        self.gog_combo.setObjectName("dlgCombo")
        _r2_gog_row.addWidget(self.gog_combo, 1)
        _gog_rescan_btn = QPushButton("↺  Rescan")
        _gog_rescan_btn.setObjectName("secondary")
        _gog_rescan_btn.clicked.connect(self._rescan_gog)
        _r2_gog_row.addWidget(_gog_rescan_btn)
        _r2_gog_v.addLayout(_r2_gog_row)
        self.gog_hint = QLabel("")
        self.gog_hint.setObjectName("fieldHint")
        _r2_gog_v.addWidget(self.gog_hint)
        self._row2_stack.addWidget(_r2_gog)   # index 2

        self._row2_stack.setParent(self._park)

        # ── Row 4: installer options (Proton+Install only) ────────────
        # Built later, in the footer (Add flow, Proton-only). Initialised
        # here because _on_type_change can fire during construction, before
        # the footer exists.

        self._inst_options_row = QWidget()
        _ior = QHBoxLayout(self._inst_options_row)
        _ior.setContentsMargins(0, 4, 0, 4)
        _ior.setSpacing(16)
        self._inst_jp_locale_cb = NAGOCheckBox("Japanese locale")
        self._inst_jp_locale_cb.setChecked(False)
        self._inst_jp_locale_cb.setToolTip(
            tips.INSTALLER_JP
        )
        # Scaling is the global rule now (Settings › Wine & Proton).
        self._inst_jp_locale_cb.setSwitch("")
        _ior.addWidget(self._inst_jp_locale_cb, 1)
        # NOTE: "Add as Tool" deliberately does NOT live here. Japanese
        # locale is a true install option (they only affect an
        # installer run); "Add as Tool" is entry classification and applies
        # equally to a portable tool picked in Browse mode. This row is
        # Install-mode-only, so hosting it here made portable tools
        # (portable MO2 etc.) impossible to flag. It's built in the footer
        # row instead, next to the Add Game button.
        self._inst_options_row.setVisible(False)
        self._inst_options_row.setParent(self._park)

        # ── Stubs for attributes not built in Add flow ────────────────
        # _gog_mode is read by _save for every GOG entry. Add never set it
        # unless a browsed exe happened to be a GOG install, so saving an
        # Import → Heroic/Lutris/Minigalaxy pick died with AttributeError
        # and the Add Game button silently did nothing.
        self._gog_mode          = "import"
        self._gog_import_source = None
        self._gog_browse_name   = ""
        self._gog_stack         = None
        self._gog_import_widget = None
        self._gog_browse_widget = None
        self.gog_exe_input      = QLineEdit()
        self._gog_browse_hint   = QLabel("")
        self._steam_name_lbl    = QLabel()

        self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
        self._gog_picked_connected = True

        # Start on the exe row, with the runner page matching `cur`.
        self._add_runner_page = {"native": 0, "proton": 1, "import": 2}.get(cur, 1)
        self._row2_stack.setCurrentIndex(0)

    # ══ Add dialog layout (same frame as Edit: banner + nav + one card) ═════
    # The nav picks the RUNNER here (Native / Proton / Import) — clicking an
    # item drives the existing runner pills, so every handler (type_combo,
    # install mode, import auto-pick, name fill) runs exactly as before.
    _V2A_PILLS = {
        "native":     ("Native",     "#0d3320", "#6ee7b7", "#dcfce7", "#166534"),
        "proton":     ("Proton",     "#2a1f00", "#fbbf24", "#fef3c7", "#92400e"),
        "steam":      ("Steam",      "#0d2540", "#7dd3fc", "#e0f2fe", "#0369a1"),
        "heroic":     ("Heroic",     "#1e0d4a", "#c084fc", "#f3e8ff", "#7e22ce"),
        "lutris":     ("Lutris",     "#3a2200", "#ffaa22", "#fff7ed", "#c2410c"),
        "minigalaxy": ("Minigalaxy", "#1e0d4a", "#c084fc", "#f3e8ff", "#7e22ce"),
    }

    def _build_add_v2(self, layout, cur: str):
        self._add_v2 = True
        is_tool = self._entity == "tool"

        # ── Banner: placeholder art until a cover/hero is picked ────────────
        self._banner = _HeroBanner()
        layout.addWidget(self._banner)
        self._name_align = Qt.AlignmentFlag.AlignLeft
        # placeholder-text-color here, not setPalette: the app QSS sets the
        # placeholder colour on polish and would override a palette tweak.
        self.name_input.setStyleSheet(
            "QTextEdit#dlgNameInput { font-size: 20px; font-weight: 700; color: #ffffff;"
            " background: transparent; border: none;"
            " selection-background-color: #3b5f8a;"
            " placeholder-text-color: rgba(255,255,255,0.45); }")
        self.name_input._ph_align = Qt.AlignmentFlag.AlignLeft
        self.name_input.setPlaceholderText(f"New {UTIL_NOUN}" if is_tool else "New Game")
        _nf = QFont(self.name_input.font())
        _nf.setPixelSize(20)
        _nf.setBold(True)
        self.name_input.setFont(_nf)
        self.name_input.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.name_input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.name_input.setFixedHeight(QFontMetrics(_nf).lineSpacing() + 6)
        self._apply_name_align()
        self._banner.info_v.addWidget(self.name_input)
        self._v2a_name_hint = QLabel("Fills in from the executable you pick")
        self._v2a_name_hint.setStyleSheet("color: #c4c4cc; font-size: 13px; background: transparent;")
        self._banner.info_v.addWidget(self._v2a_name_hint)
        self.name_input.textChanged.connect(
            lambda: self._v2a_name_hint.setVisible(not self.name_input.toPlainText().strip()))
        self._v2a_name_hint.setVisible(not self.name_input.toPlainText().strip())
        # Runner pill (+ NW.js pill) top-left, same strip as Edit.
        self._v2a_pill = QLabel()
        self._v2a_pill.setFixedHeight(24)
        self._v2a_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner.top_h.addWidget(self._v2a_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._nwjs_pill.setFixedHeight(24)
        self._nwjs_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner.top_h.addWidget(self._nwjs_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._banner.top_h.addStretch(1)
        self._banner.cover_btn.clicked.connect(self._open_art_picker)
        self._banner.hero_btn.clicked.connect(self._open_hero_picker)
        self._banner.icon_btn.clicked.connect(self._open_icon_picker)
        self._banner.hero_btn.hide()
        self._banner.icon_btn.hide()
        self._pending_hero_path = ""
        self._pending_icon_path = ""
        self._iw = None
        self._hw = None
        self._auto_hw = None
        self._v2_refresh_banner()

        # ── Body: runner bar + pane (same frame as Edit) ────────────────────
        body = QWidget()
        bh = QVBoxLayout(body)
        bh.setContentsMargins(20, 12, 20, 14)
        bh.setSpacing(12)
        nav, nv = _v2_segbar()
        pane, pv = section_pane()
        page, v = section_page()
        pv.addWidget(section_scroll(page))
        bh.addWidget(nav, 0)
        bh.addWidget(pane, 1)
        layout.addWidget(body, 1)

        # Nav = the runner pills. Tools are Proton-only: one item.
        self._v2a_nav = {}
        _items = ([("proton", "cpu", UTIL_NOUN, f"Windows {_util}")] if is_tool else
                  [("native", "app-window", "Native", "Linux game"),
                   ("proton", "cpu", "Proton", "Windows game"),
                   ("import", "stack", "Import", self._v2a_import_status())])
        _btn_for = {b.property("runnerValue"): b for b in self._runner_btns}
        for _key, _ic, _lb, _st in _items:
            it = _SegTab(_ic, _lb)
            it.setStatus(_st)
            _b = _btn_for.get(_key)
            if _b is not None and not _b.isEnabled():
                it.setEnabled(False)
                it.setToolTip(_b.toolTip())
            it.clicked.connect(lambda _=False, k=_key: self._v2a_go(k))
            nv.addWidget(it, 1)
            self._v2a_nav[_key] = it
        # A one-tab bar is a control that does nothing — Add Tool skips it.
        nav.setVisible(not is_tool)

        # Heading row: title + (Proton) Installed / Run installer switch.
        # Fixed-height row so the card's content doesn't jump when the
        # Installed / Run installer switch comes and goes with the runner.
        _hrw = QWidget()
        _hrw.setFixedHeight(32)
        _hr = QHBoxLayout(_hrw)
        _hr.setContentsMargins(0, 0, 0, 0)
        self._v2a_heading = section_title("")
        _hr.addWidget(self._v2a_heading)
        _hr.addStretch(1)
        # NAGO's choice bar, 32 tall to fit this fixed-height heading row.
        _modes = ("browse", "install")
        self._v2a_mode = NAGOChoiceBar(("Installed", "Run installer"), height=24)
        self._v2a_mode.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._v2a_mode.setFixedWidth(260)
        self._v2a_mode.changed.connect(lambda k, ms=_modes: (self._on_proton_mode_picked(ms[k]),
                                                              self._v2a_sync()))
        _hr.addWidget(self._v2a_mode)
        self._v2a_count = QLabel("")
        self._v2a_count.setObjectName("fieldHint")
        _hr.addWidget(self._v2a_count)
        v.addWidget(_hrw)

        # Files (Native / Proton / Tool): the existing exe page, as is.
        self._v2a_files = QWidget()
        _fv = QVBoxLayout(self._v2a_files)
        _fv.setContentsMargins(0, 0, 0, 0)
        _fv.setSpacing(12)
        # The whole row-2 stack, not its exe page: Import's source buttons
        # switch this stack's page by index, so its pages must stay in it.
        # While a Native/Proton runner is active it sits on the exe page; on
        # Import this box is hidden and the list below replaces the combos.
        _fv.addWidget(self._row2_stack)
        _fv.addWidget(self._inst_options_row)
        # Found / not-found hint belongs right under the exe's Browse row.
        self._exe_card_layout.insertWidget(3, self.exe_hint)
        _fv.addWidget(self._use_nwjs_cb)
        self._use_nwjs_cb.setSwitch("Runs RPG Maker MV/MZ without Wine", label="NW.js runtime")
        _fv.addWidget(self._store_hint_widget)
        v.addWidget(self._v2a_files)

        # One joined control for browsing a store and searching all stores.
        self._v2a_import = QWidget()
        _iv = QVBoxLayout(self._v2a_import)
        _iv.setContentsMargins(0, 0, 0, 0)
        _iv.setSpacing(12)
        bar = QWidget()
        _ch = QHBoxLayout(bar)
        _ch.setContentsMargins(0, 0, 0, 0)
        _ch.setSpacing(0)
        # One dropdown of the launchers that were actually found: the apps
        # (Steam, Heroic, ...) first, then launcher Utilities with their game
        # counts. A button bar ran out of room at four sources. The old
        # buttons stay (hidden) as the state the rest of the dialog reads,
        # and the dropdown clicks them.
        _found = [b for b in self._import_src_btns if b.isEnabled()]
        for _sb in self._import_src_btns:
            _sb.setParent(self._v2a_import)
            _sb.hide()
            if _sb.isEnabled():
                _sb.clicked.connect(lambda _=False: self._v2a_after_source())
        self._v2a_src_combo = None
        if _found:
            _combo = self._v2a_src_combo = NAGOComboBox()
            _apps = [b for b in _found
                     if not str(b.property("importValue")).startswith("utility:")]
            _utils = [b for b in _found if b not in _apps]
            for _b in _apps:
                _combo.addItem(_b.icon(), _b.text().strip(), _b.property("importValue"))
            if _apps and _utils:
                _combo.insertSeparator(_combo.count())
            for _b in _utils:
                _n = int(_b.property("importCount") or 0)
                _combo.addItem(self._v2a_util_icon(_b.property("importValue")),
                               _b.text().strip(), _b.property("importValue"))
                _combo.setItemData(_combo.count() - 1, f"{_n} game{'' if _n == 1 else 's'}",
                                   _COMBO_DETAIL_ROLE)
            _combo.setIconSize(QSize(18, 18))
            # Bound methods, not closures over the combo: closures add
            # reference cycles that keep a closed dialog around for the
            # cycle collector (see theme.restyle_app).
            self._v2a_src_by_val = {b.property("importValue"): b for b in _found}
            _combo.currentIndexChanged.connect(self._v2a_src_picked)
            for _sb in _found:
                _sb.toggled.connect(self._v2a_src_sync)
                if _sb.isChecked():
                    self._v2a_src_show(_sb)
            _combo.setAccessibleName("Browse store")
            _combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            _combo.setStyleSheet("QComboBox#dlgCombo { border-top-right-radius: 0; border-bottom-right-radius: 0; }")
            _ch.addWidget(_combo, 3)
        _iv.addWidget(bar)
        self._v2a_search = QLineEdit()
        self._v2a_search.setObjectName("dlgInput")
        self._v2a_search.setPlaceholderText("Search all stores")
        self._v2a_search.setAccessibleName("Search installed games in all stores")
        self._v2a_search.setStyleSheet("QLineEdit#dlgInput { border-top-left-radius: 0; border-bottom-left-radius: 0; border-left: none; }")
        if _found:
            height = max(_combo.sizeHint().height(), self._v2a_search.sizeHint().height(), 36)
            _combo.setFixedHeight(height)
            self._v2a_search.setFixedHeight(height)
        self._v2a_search.setClearButtonEnabled(True)
        self._v2a_search.textChanged.connect(self._v2a_filter)
        _ch.addWidget(self._v2a_search, 3)
        self._v2a_list = QListWidget()
        self._v2a_list.setItemDelegate(_ImportListDelegate(self._v2a_list))
        self._v2a_list.setUniformItemSizes(True)
        self._v2a_list.setMinimumHeight(150)
        self._v2a_list.currentRowChanged.connect(self._v2a_pick_row)
        _iv.addWidget(self._v2a_list, 1)
        # Large stretch: when Import is showing, the list takes the card's
        # spare height instead of sharing it with the trailing stretch.
        v.addWidget(self._v2a_import, 100)

        # Proton version — Proton runner, tools, and GOG-store imports.
        self._v2a_proton = QWidget()
        _pv2 = QVBoxLayout(self._v2a_proton)
        _pv2.setContentsMargins(0, 0, 0, 0)
        _pv2.setSpacing(12)
        _pv2.addWidget(section_divider())
        _pv2.addWidget(self._v2_field("Proton/Wine" if is_tool else "Proton",
                                      self.proton_selector))
        # Add keeps the common case to one combo: the found-count hint was
        # hidden here before (it sat in the custom-path row), and stays so.
        if self.proton_selector.hint_lbl is not None:
            self.proton_selector.hint_lbl.hide()
        v.addWidget(self._v2a_proton)
        v.addStretch(1)

        # The runner can change WITHOUT the nav: browsing a Windows .exe under
        # Native flips to Proton (and a Linux file back), and an exe inside a
        # Steam library hands over to the Steam importer. So the nav reads the
        # pills' state instead of remembering its own, and every pill / source
        # / type change re-syncs it — deferred one tick so the handler that
        # caused it has finished filling the combos first.
        _later = lambda *_a: QTimer.singleShot(0, self._v2a_sync)
        self.type_combo.currentIndexChanged.connect(_later)
        for _b in self._runner_btns:
            _b.toggled.connect(_later)
        for _sb in self._import_src_btns:
            _sb.toggled.connect(_later)
        self._v2a_list_src = None
        self._search_games = {}
        self.accepted.connect(self._v2a_remember_selection)
        self._v2a_sync()

    def _v2a_remember_selection(self):
        # Automatic selections while typing must not write config on every switch.
        if self._valid_import_selection():
            self._remember_import_source(self._v2a_source())

    def _v2a_src_picked(self, i: int):
        """Dropdown pick → click that source's hidden button."""
        b = self._v2a_src_by_val.get(self._v2a_src_combo.itemData(i))
        if b is not None and not b.isChecked():
            self._v2a_search.blockSignals(True)
            self._v2a_search.clear()
            self._v2a_search.blockSignals(False)
            b.click()

    def _v2a_src_sync(self, on: bool):
        """A source button turned on (by any path) → show it in the dropdown."""
        if on and self.sender() is not None:
            self._v2a_src_show(self.sender())

    def _v2a_src_show(self, button):
        c = self._v2a_src_combo
        i = c.findData(button.property("importValue"))
        if i >= 0 and i != c.currentIndex():
            c.blockSignals(True)
            c.setCurrentIndex(i)
            c.blockSignals(False)

    def _v2a_import_status(self) -> str:
        """The Import tab's second line: up to two launcher names, else a count."""
        names = [b.text().strip() for b in self._import_src_btns if b.isEnabled()]
        if not names:
            return "No launchers found"
        return " · ".join(names) if len(names) <= 2 else f"{len(names)} launchers"

    def _v2a_util_icon(self, value: str) -> QIcon:
        """A launcher Utility's own icon when it has one, else GOG's mark for
        Galaxy and the Utilities icon for the rest."""
        u = self._launcher_util(value) or {}
        path = u.get("icon_path") or ""
        if path and Path(path).is_file():
            return QIcon(path)
        color = "#18181b" if _current_theme() == "light" else _tint("#ffffff")
        if u.get("kind") == "gog":
            return store_icon("gogdotcom", 18, color)
        return ph_icon("toolbox", 18)

    def _v2a_go(self, key: str):
        """Nav click → the matching runner pill (exactly as clicking it did)."""
        it = self._v2a_nav.get(key)
        if it is None or not it.isEnabled():
            return
        _b = next((b for b in self._runner_btns if b.property("runnerValue") == key), None)
        if _b is not None and not _b.isChecked():
            _b.click()
        self._v2a_sync()

    def _v2a_source(self) -> str:
        for b in getattr(self, "_import_src_btns", []):
            if b.isChecked():
                return str(b.property("importValue") or "")
        return ""

    def _v2a_sync(self):
        if not getattr(self, "_add_v2", False):
            return
        is_tool = self._entity == "tool"
        run = next((b.property("runnerValue") for b in self._runner_btns
                    if b.isChecked()), "proton")
        if is_tool or run not in ("native", "proton", "import"):
            run = "proton"
        # Import shown with a different source than the list was built from
        # (a programmatic pick, e.g. the Steam-library takeover) → rebuild.
        if run != "import":
            self._v2a_list_src = None
            self._search_games.clear()
        if run == "import" and self._v2a_source() != getattr(self, "_v2a_list_src", None):
            self._v2a_after_source()
            return
        for k, it in self._v2a_nav.items():
            it.setActive(k == run)
        if hasattr(self, "_save_btn"):
            self._save_btn.setEnabled(run != "import" or self._valid_import_selection())
        self._v2a_heading.setText({"native": "LINUX GAME", "import": "INSTALLED GAMES"}.get(
            run, f"WINDOWS {UTIL_NOUN.upper()}" if is_tool else "WINDOWS GAME"))
        self._v2a_mode.setVisible(run == "proton")
        _mode = getattr(self, "_proton_install_mode", "browse")
        self._v2a_mode.setCurrent(1 if _mode == "install" else 0)
        self._v2a_files.setVisible(run in ("native", "proton"))
        self._v2a_import.setVisible(run == "import")
        self._v2a_count.setVisible(run == "import")
        kind = self.type_combo.currentData()
        self._v2a_proton.setVisible(run == "proton" or (run == "import" and kind == "gog"))
        _key = self._v2a_source() if run == "import" else run
        _p = self._V2A_PILLS.get(_key) or self._V2A_PILLS["proton"]
        _u = self._launcher_util(_key) if _key.startswith("utility:") else None
        if _u:
            # Launcher imports: the launcher's name, in GOG's colours for
            # Galaxy and Proton's for the rest (they run as Proton games).
            _base = self._V2A_PILLS["minigalaxy" if _u["kind"] == "gog" else "proton"]
            _p = (LAUNCHER_LABELS[_u["kind"]], *_base[1:])
        lt = _current_theme() == "light"
        self._v2a_pill.setText(_p[0])
        self._v2a_pill.setStyleSheet(
            f"color: {_p[4] if lt else _p[2]}; background: {_p[3] if lt else _p[1]};"
            " border-radius: 5px; padding: 2px 9px; font-size: 13px; font-weight: 700;")
        self._v2a_pill.setVisible(bool(_key))

    def _v2a_after_source(self):
        self._v2a_list_src = self._v2a_source()
        self._v2a_build_results(bool(self._v2a_search.text().strip()))
        self._v2a_filter(self._v2a_search.text())

    def _v2a_build_results(self, searching):
        """Keep row indices relative to their own store, including duplicate titles."""
        src = self._v2a_source()
        lst = self._v2a_list
        lst.blockSignals(True)
        lst.clear()
        self._search_games.clear()
        try:
            library = editor_data.import_index()
        except Exception:
            library = set(), set(), set()
        stores = [src] if src else []
        if searching and src:
            stores.extend(key for key in self._v2a_src_by_val if key != src)
        for key in stores:
            if key == "steam":
                if not getattr(self, "_steam_populated", False):
                    self._populate_steam_games()
                games = [dict(name=self.steam_combo.itemText(i).rsplit("  —  appid", 1)[0],
                              appid=self.steam_combo.itemData(i)) for i in range(self.steam_combo.count())]
            elif key == src:
                games = [self.gog_combo.itemData(i) for i in range(self.gog_combo.count())]
            else:
                games = self._import_games(key, local_only=True)
            if searching:
                self._search_games[key] = games
            self._v2a_append_games(key, games, library, searching)
        if not lst.count() and src and not searching:
            label = self._v2a_src_by_val[src].text().strip()
            empty = QListWidgetItem(f"No games found in {label}")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            lst.addItem(empty)
        lst.blockSignals(False)

    def _v2a_append_games(self, src, games, library, searching):
        appids, exes, folders = library
        lst = self._v2a_list
        combo = self.steam_combo if src == "steam" else self.gog_combo
        label = self._v2a_src_by_val[src].text().strip()
        active = src == self._v2a_source()
        for i, game in enumerate(games):
            if not game:
                continue
            if src == "steam":
                if not game["appid"]:
                    continue
                in_lib = str(game["appid"]) in appids
                unavailable = False
                hint = f"appid {game['appid']}"
            else:
                exe = game.get("exe_path") or ""
                if exe and not Path(exe).is_file():
                    continue
                folder = str(game.get("install_dir") or game.get("install_path") or "").rstrip("/")
                in_lib = exe in exes if exe else folder in folders
                unavailable = not exe
                hint = game.get("source", "")
            item = QListWidgetItem(game["name"].strip())
            item.setData(Qt.ItemDataRole.UserRole, i)
            item.setData(Qt.ItemDataRole.UserRole + 2, src)
            if in_lib or unavailable:
                hint = "In library" if in_lib else "Executable not found"
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                item.setForeground(QColor(_t("#5a5a62", "#a1a1aa")))
                if searching:
                    hint = f"{label} · {hint}"
            elif searching:
                hint = label
            item.setData(Qt.ItemDataRole.UserRole + 1, hint)
            item.setToolTip(f"{game['name']} — {hint}")
            lst.addItem(item)
            if active and i == combo.currentIndex() and not (in_lib or unavailable):
                lst.setCurrentItem(item)

    def _v2a_filter(self, text: str):
        q = text.strip().casefold()
        if not self._v2a_source():
            return
        if bool(q) != bool(self._search_games):
            self._v2a_build_results(bool(q))
        lst = self._v2a_list
        first = -1
        count = 0
        for r in range(lst.count()):
            it = lst.item(r)
            it.setHidden(bool(q) and q not in it.text().casefold())
            if not it.isHidden() and it.flags() & Qt.ItemFlag.ItemIsEnabled:
                count += 1
                if first < 0:
                    first = r
        self._v2a_count.setText(f"{count} game{'s' if count != 1 else ''} to import")
        if not self._valid_import_selection():
            lst.setCurrentRow(first)
            if first < 0 and self.name_input.toPlainText().strip() == self._name_auto:
                self.name_input.clear()
        elif not self.name_input.toPlainText().strip():
            # Clearing a no-match query rebuilt the list with signals blocked.
            self._v2a_pick_row(lst.currentRow())
        self._v2a_sync()

    def _valid_import_selection(self):
        item = self._v2a_list.currentItem()
        src = self._v2a_source()
        combo = self.steam_combo if src == "steam" else self.gog_combo
        return bool(src and src == self._v2a_list_src and item and not item.isHidden()
                    and item.flags() & Qt.ItemFlag.ItemIsEnabled
                    and item.data(Qt.ItemDataRole.UserRole + 2) == src
                    and item.data(Qt.ItemDataRole.UserRole) == combo.currentIndex())

    def _v2a_pick_row(self, row: int):
        it = self._v2a_list.item(row) if row >= 0 else None
        if not it or it.isHidden() or not it.flags() & Qt.ItemFlag.ItemIsEnabled:
            return
        src = it.data(Qt.ItemDataRole.UserRole + 2)
        idx = it.data(Qt.ItemDataRole.UserRole)
        if src != self._v2a_source():
            # Reuse the exact scan that produced the row. A rescan could
            # reorder the games and turn this index into another installation.
            self._v2a_list_src = src
            self._on_import_source_picked(src, search_games=self._search_games[src])
        combo = self.steam_combo if src == "steam" else self.gog_combo
        if combo.currentIndex() != idx:
            combo.setCurrentIndex(idx)
        else:
            (self._on_steam_game_picked if combo is self.steam_combo
             else self._on_gog_game_picked)(idx)
        self._v2a_sync()
