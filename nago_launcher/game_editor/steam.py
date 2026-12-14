"""Steam launch options, generator controls and clipboard handling."""

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QIntValidator
from PyQt6.QtWidgets import QApplication, QLineEdit, QPushButton, QSizePolicy, QTextEdit

from ..logs import _NAGOLog
from ..icons import ph_icon
from ..widgets_base import NAGOCheckBox
from ..prefix import mangohud_fps_cycle
from ..display import _gamescope_resolution
from .. import steam_options
from ..combos import NAGOComboBox
from .. import tooltips as tips


class SteamControls:
    def _build_steam_controls(self):
        # ── Steam Launch Options generator (Steam entries only) ───────────────
        # Translators, not control panels. Nothing on these three cards changes
        # how NAGO launches anything — every widget's only job is to compose
        # the one-line string in the last card, which the user pastes into
        # Steam > Properties > General > Launch Options.
        #
        # NAGO cannot inject into a Steam launch: the launch is
        # `steam://rungameid/<appid>`, so Steam owns the process and there is
        # nothing to attach an environment to. That is why the args/env/hooks
        # cards are hidden for Steam. These give back the subset Steam itself
        # can act on.
        #
        # INCLUSION RULE: a control appears only if Steam (or the wrapper named
        # in the string) actually reads what it emits. Deliberately absent,
        # with reasons, so nobody "restores" them later:
        #   PROTONPATH               Steam picks the runner from its own
        #                            compatibility dropdown; the var is ignored.
        #   WINEPREFIX /
        #   STEAM_COMPAT_DATA_PATH   Steam owns compatdata and sets these.
        #   GAMEID / STORE /
        #   PROTONFIXES_DISABLE      umu-only. Valve's Proton never reads them.
        #   PROTON_VERB /
        #   STEAM_COMPAT_LIBRARY_PATHS  set by Steam itself.
        #   pre/post-launch hooks    no mechanism exists in a launch-options
        #                            string.
        # Proton-CachyOS and GE-Proton 11+ can handle PROTON_FSR4_UPGRADE
        # and PROTON_USE_OPTISCALER directly from Steam launch options.
        # These builds manage the DLLs inside Steam's compatdata.

        def _so_cb(label, width, tip=""):
            _c = NAGOCheckBox(label)
            _c.setPinnedWidth(width)
            if tip:
                _c.setToolTip(tip)
            return _c

        # Gamescope — a wrapper command that brackets %command%, not a Proton
        # environment variable.
        self._st_gamescope = _so_cb(
            "Enable", 92,
            tips.ST_GAMESCOPE)

        # Resolution is BAKED IN, unlike NAGO's own launch path which re-reads
        # it from the display every time. A launch-options string is static
        # text — it cannot probe anything — so these three fields prefill from
        # the current display once and are then the user's to edit. Without
        # that, changing monitor would silently leave a wrong resolution
        # pasted in Steam.
        #
        # The probe is LAZY (_prefill_steam_gs_res, called from _on_type_change
        # for Steam entries only). Doing it during _build() cost a
        # `kscreen-doctor -o` subprocess — on the UI thread, with a 3s timeout —
        # every time ANY Add/Edit dialog was constructed.
        def _st_num(val, width=88, tip=""):
            _e = QLineEdit(str(val))
            _e.setObjectName("dlgInput")
            _e.setFixedWidth(width)
            _e.setValidator(QIntValidator(1, 32767, self))
            if tip:
                _e.setToolTip(tip)
            return _e

        self._st_gs_prefilled = False
        # "<w>x<h>@<r>" that the display probe last wrote into the three fields.
        # Persisted in the blob; see _prefill_steam_gs_res for what it is for.
        self._st_gs_probed = ""
        self._st_gs_w = _st_num("", tip=tips.ST_GS_W)
        self._st_gs_h = _st_num("", tip=tips.ST_GS_H)
        self._st_gs_r = _st_num("", tip=tips.ST_GS_R)

        # HDR is NOT gated on gamescope. A Proton build carrying the Wayland
        # driver (Proton-CachyOS, TKG, GE with it enabled) reaches HDR directly
        # through the compositor with PROTON_ENABLE_WAYLAND=1.
        #
        # The two routes need DIFFERENT and mutually exclusive variables, which
        # is why _rebuild_steam_opts branches on the gamescope box rather than
        # emitting one fixed set:
        #   with gamescope     DXVK_HDR=1 + --hdr-enabled
        #   without gamescope  PROTON_ENABLE_WAYLAND=1 PROTON_USE_WAYLAND=1
        #                      PROTON_ENABLE_HDR=1 PROTON_USE_HDR=1
        # Both routes use proton_display_env so a Steam entry
        # asks for HDR exactly the way a Proton entry does. ENABLE_HDR_WSI is
        # NOT emitted at all: it belongs to the vk-hdr-layer, which is now only
        # needed by NVIDIA users on drivers older than 595.58.03.
        # No switch of its own: the Edit layout ties it to the Display HDR box.
        self._st_hdr = _so_cb("HDR", 64)

        self._st_mangohud = _so_cb("MangoHud", 0, tips.ST_MANGOHUD)
        self._st_fps_combo = NAGOComboBox()
        self._st_fps_combo.setObjectName("dlgCombo")
        for _fl, _fv in (("Off", 0), ("30", 30), ("60", 60), ("72", 72),
                         ("90", 90), ("120", 120), ("144", 144), ("165", 165), ("240", 240)):
            self._st_fps_combo.addItem(_fl, userData=_fv)
        self._st_fps_combo.setFixedWidth(88)
        self._st_fps_combo.setToolTip(tips.ST_FPS)

        # ntsync is a three-way value, not a checkbox. On the Proton builds
        # that carry ntsync it is OPT-IN (PROTON_USE_NTSYNC=1 turns it on,
        # PROTON_NO_NTSYNC=1 forces it off). NAGO's own card offers just the
        # disable because NAGO pins its own runners; Steam's runner is
        # whatever the user picked in Steam, so both directions are meaningful.
        # The Edit layout shows it as a switch (auto/on ↔ off).
        #
        # "off" emits BOTH vars. Not redundancy: the usual way to enable
        # ntsync is exporting PROTON_USE_NTSYNC=1 from a shell profile, and
        # Steam inherits the shell it was started from — so a leftover USE=1
        # can re-enable it straight after NO=1 asked for it off, depending on
        # which name the build checks.
        self._st_ntsync_combo = NAGOComboBox()
        for _lbl_t, _val in (("ntsync auto", ""), ("ntsync on", "on"),
                             ("ntsync off", "off")):
            self._st_ntsync_combo.addItem(_lbl_t, userData=_val)

        self._st_no_esync = _so_cb("No Esync", 0, tips.ST_NO_ESYNC)
        self._st_no_fsync = _so_cb("No Fsync", 0, tips.ST_NO_FSYNC)
        self._st_wow64 = _so_cb(
            "wow64", 0,
            tips.ST_WOW64)
        self._st_jp_locale = _so_cb("JP locale", 0)
        self._st_legacy_dx = _so_cb("Legacy DirectX", 0, tips.LEGACY_DX)
        # HOST_LC_ALL, not LC_ALL or a bare LANG. Modern Proton starts Wine
        # with LC_ALL=C, which swallows a LANG set in launch options;
        # HOST_LC_ALL is the documented way to have Proton set the locale
        # itself. LANG rides along for the non-Wine side of the container.
        self._st_jp_locale.setToolTip(tips.ST_JP)

        # ── Upscaling ─────────────────────────────────────────────────────────
        # Both of these are handled by the Proton build itself when it sees the
        # variable — nothing has to be staged in the prefix first — so they
        # travel in a launch-options string exactly like the sync flags above.
        # Needs Proton-CachyOS or GE-Proton 11+ selected as the game's
        # compatibility tool in Steam; the vars are inert on anything else.
        # Each combo's "Off" entry is the disabled state; the Edit layout puts
        # a switch in front of it (_v2_bind_steam_combo).
        #
        # "Auto" emits PROTON_FSR4_UPGRADE=1, which is the variable's original
        # boolean form — 1 fetches the latest known-good DLL. Recent builds
        # restrict the pinned versions they will download, and AMD has
        # delisted several of the 4.0.x DLLs from its symbol server, so a
        # specific version can simply fail to fetch where Auto succeeds. A pin
        # goes in the Env box, which the generator emits last so it wins.
        self._st_fsr4_combo = NAGOComboBox()
        self._st_fsr4_combo.addItem("Off", userData="")
        self._st_fsr4_combo.addItem("Auto", userData="1")

        self._st_opti_combo = NAGOComboBox()
        self._st_opti_combo.setObjectName("dlgCombo")
        # On/off is the switch (_st_opti_sw); the dropdown only says how, and
        # keeps its pick, greyed, while the switch is off.
        self._st_opti_sw = NAGOCheckBox("OptiScaler")
        self._st_opti_sw.toggled.connect(self._st_opti_combo.setEnabled)
        # "Auto" emits PROTON_USE_OPTISCALER=1 and NO name, leaving protonfixes
        # on its own default — upscalers.py reads
        # env.get('PROTON_OPTISCALER_NAME', 'dxgi.dll'), so omitting the name is
        # not "no hijack", it is dxgi.dll chosen by the thing that knows which
        # symlinks it installed.
        #
        # Prefer it here. Steam launches these games itself, so NAGO can't put
        # its own OptiScaler beside the exe at launch the way it does for
        # Proton/GOG entries: Steam entries keep Proton's prefix-wide one.
        # Steam manages compatdata. NAGO cannot verify the installed DLL aliases, and
        # unsupported names fail silently. Offer only known aliases.
        self._st_opti_combo.addItem("Auto", userData="auto")
        for _dll in ("dxgi.dll", "d3d12.dll", "dbghelp.dll", "winmm.dll"):
            self._st_opti_combo.addItem(_dll, userData=_dll)
        # 133, not less: that is the widest entry ("dbghelp.dll", 78px of text)
        # plus the 55px of arrow and padding the dlgCombo style adds.
        self._st_opti_combo.setFixedWidth(133)
        self._st_opti_combo.setToolTip(
            tips.ST_OPTI)

        # ── The generated line ────────────────────────────────────────────────
        self._st_env_input = QLineEdit()
        self._st_env_input.setObjectName("dlgInputMono")
        self._st_env_input.setPlaceholderText("e.g. PROTON_LOG=1 DXVK_HUD=fps")
        self._st_env_input.setToolTip(tips.ST_ENV)
        self._st_args_input = QLineEdit()
        self._st_args_input.setObjectName("dlgInputMono")
        self._st_args_input.setPlaceholderText("e.g. -novid +exec user.cfg")
        self._st_args_input.setToolTip(tips.ST_ARGS)
        # Read-only and wrapping, but the CONTENT is a single logical line
        # with no newline in it. The wrap is WidgetWidth (visual only), so
        # both the copy button and a manual Ctrl+A/Ctrl+C hand Steam exactly
        # one line, which is all its Launch Options field accepts.
        self._st_output = QTextEdit()
        self._st_output.setObjectName("dlgInputMono")
        self._st_output.setReadOnly(True)
        self._st_output.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._st_output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._st_output.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._st_output.setMinimumHeight(56)
        self._st_output.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Expanding)
        self._st_output.setToolTip(tips.ST_OUTPUT)
        self._st_copy_btn = QPushButton()
        self._st_copy_btn.setIcon(ph_icon("copy", 22))
        self._st_copy_btn.setObjectName("secondary")
        self._st_copy_btn.setFixedWidth(52)
        self._st_copy_btn.setToolTip(self._STEAM_OPTS_COPY_TIP)
        self._st_copy_btn.clicked.connect(self._on_steam_opts_copy)
        for _w in (self._st_gamescope, self._st_gs_w, self._st_gs_h, self._st_gs_r,
                   self._st_hdr, self._st_mangohud, self._st_fps_combo,
                   self._st_ntsync_combo, self._st_no_esync, self._st_no_fsync,
                   self._st_wow64, self._st_jp_locale, self._st_legacy_dx,
                   self._st_fsr4_combo, self._st_opti_combo, self._st_opti_sw,
                   self._st_env_input,
                   self._st_args_input, self._st_output, self._st_copy_btn):
            _w.setParent(self._park)

        # Restore saved state, then wire every control to the regenerator.
        self._load_steam_opts_state(self.game.get("steam_opts", ""))
        for _w in (self._st_no_esync, self._st_no_fsync,
                   self._st_wow64, self._st_jp_locale, self._st_legacy_dx,
                   self._st_mangohud, self._st_gamescope, self._st_hdr,
                   self._st_opti_sw):
            _w.toggled.connect(self._rebuild_steam_opts)
        for _c in (self._st_fps_combo, self._st_ntsync_combo,
                   self._st_fsr4_combo, self._st_opti_combo):
            _c.currentIndexChanged.connect(self._rebuild_steam_opts)
        for _w in (self._st_gs_w, self._st_gs_h, self._st_gs_r,
                   self._st_env_input, self._st_args_input):
            _w.textChanged.connect(self._rebuild_steam_opts)
        # A whole launch line pasted into either field gets split into the
        # right ones (see _st_split_pasted_line).
        self._st_env_input.textChanged.connect(
            lambda *_: self._st_split_pasted_line(self._st_env_input))
        self._st_args_input.textChanged.connect(
            lambda *_: self._st_split_pasted_line(self._st_args_input))
        # The FPS cap is usable with MangoHud off (hidden HUD, see
        # _rebuild_steam_opts); the switch's subtitle says which.
        self._st_mangohud.toggled.connect(lambda _c: self._sync_mh_desc())
        self._st_fps_combo.currentIndexChanged.connect(lambda _i: self._sync_mh_desc())

        self._rebuild_steam_opts()

    def _st_opti_value(self) -> str:
        """Steam OptiScaler as saved / emitted: "" while the switch is off,
        else the dropdown's pick ("auto" or a DLL name)."""
        if not self._st_opti_sw.isChecked():
            return ""
        return self._st_opti_combo.currentData() or "auto"

    def _v2_bind_steam_combo(self, sw, combo, default_on):
        """Steam FSR4 / OptiScaler: a switch in front of the existing combo.
        The combo keeps its "Off" item, so the generator and the saved JSON
        are untouched — the switch just drives it to Off and back."""
        sw.setChecked(bool(combo.currentData()))
        combo.setEnabled(sw.isChecked())

        def _on_sw(on):
            combo.setEnabled(on)
            if on and not combo.currentData():
                _i = combo.findData(default_on)
                combo.setCurrentIndex(_i if _i >= 0 else 1)
            elif not on and combo.currentData():
                combo.setCurrentIndex(combo.findData(""))

        def _on_combo(_i):
            _has = bool(combo.currentData())
            if _has != sw.isChecked():
                sw.blockSignals(True)
                sw.setChecked(_has)
                sw.blockSignals(False)
                combo.setEnabled(_has)
        sw.toggled.connect(_on_sw)
        combo.currentIndexChanged.connect(_on_combo)

    # ── Steam Launch Options generator ────────────────────────────────────
    _STEAM_OPTS_COPY_TIP = tips.ST_COPY

    def _load_steam_opts_state(self, raw: str):
        """Restore the generator's controls from the stored JSON blob.

        Tolerant by design: a missing, empty or corrupt value leaves the
        widgets at their constructed defaults rather than raising inside
        _build(). A half-restored generator is a cosmetic problem; an
        exception here would take the whole Edit dialog down."""
        d, self._st_opts_had_saved = steam_options.load_options(raw)
        for _w, _k in ((self._st_no_esync, "no_esync"), (self._st_no_fsync, "no_fsync"),
                       (self._st_wow64, "wow64"), (self._st_legacy_dx, "legacy_dx"),
                       (self._st_jp_locale, "jp_locale"), (self._st_mangohud, "mangohud"),
                       (self._st_gamescope, "gamescope"), (self._st_hdr, "hdr")):
            _w.setChecked(bool(d.get(_k, 0)))

        for _c, _k in ((self._st_ntsync_combo, "ntsync"),
                       (self._st_fsr4_combo, "fsr4_ver"),
                       (self._st_opti_combo, "opti_dll")):
            for _i in range(_c.count()):
                if _c.itemData(_i) == d.get(_k):
                    _c.setCurrentIndex(_i)
                    break
        self._st_opti_sw.setChecked(bool(d.get("opti_dll")))
        self._st_opti_combo.setEnabled(self._st_opti_sw.isChecked())

        for _i in range(self._st_fps_combo.count()):
            if self._st_fps_combo.itemData(_i) == d.get("fps_limit"):
                self._st_fps_combo.setCurrentIndex(_i)
                break

        # Blank stored resolution means "never saved" — keep the detected
        # prefill the fields were constructed with rather than blanking them.
        for _e, _k in ((self._st_gs_w, "gs_w"), (self._st_gs_h, "gs_h"),
                       (self._st_gs_r, "gs_r")):
            _v = str(d.get(_k, "") or "").strip()
            if _v:
                _e.setText(_v)
        self._st_gs_probed = str(d.get("gs_probed", "") or "")
        self._st_env_input.setText(str(d.get("env", "") or ""))
        self._st_args_input.setText(str(d.get("args", "") or ""))

    def _prefill_steam_gs_res(self):
        """Fill or refresh the gamescope resolution fields from the display.

        Runs at most once per dialog, deferred until the cards are actually
        shown (the probe is a `kscreen-doctor -o` subprocess on the UI thread,
        and native/Proton entries never display these cards).

        Three cases:
          * no saved blob            -> probe and fill.
          * fields still hold exactly what the probe last wrote -> probe again
            and update. Without this, changing monitor or refresh rate leaves
            every saved Steam entry pinned to the old mode, silently, because
            a launch-options string is static text and cannot re-read anything
            at launch the way NAGO's own gamescope path does.
          * fields differ from that  -> hand-edited, or deliberately cleared so
            the emitter omits -W/-H/-r. Left alone permanently.

        The stored fingerprint is what makes the last two distinguishable. A
        blob written before the fingerprint existed has none, so it falls into
        the third case and is never touched — conservative, which is the right
        way round for a value the user may have chosen on purpose (capping
        gamescope below the panel's rate is a legitimate thing to want)."""
        if self._st_gs_prefilled:
            return
        self._st_gs_prefilled = True
        _cur = "{}x{}@{}".format(self._st_gs_w.text().strip(),
                                 self._st_gs_h.text().strip(),
                                 self._st_gs_r.text().strip())
        if self._st_opts_had_saved and _cur != (self._st_gs_probed or ""):
            return
        try:
            _w, _h, _r = _gamescope_resolution()
        except Exception:
            _w, _h, _r = (1920, 1080, 60)
        for _e, _v in ((self._st_gs_w, _w), (self._st_gs_h, _h), (self._st_gs_r, _r)):
            _e.setText(str(_v))
        self._st_gs_probed = f"{_w}x{_h}@{_r}"
        self._rebuild_steam_opts()

    def _steam_opts_state(self) -> dict:
        """Current control states, for serialisation into the steam_opts column."""
        return {
            "no_esync":  int(self._st_no_esync.isChecked()),
            "no_fsync":  int(self._st_no_fsync.isChecked()),
            "ntsync":    self._st_ntsync_combo.currentData() or "",
            "wow64":     int(self._st_wow64.isChecked()),
            "jp_locale": int(self._st_jp_locale.isChecked()),
            "legacy_dx": int(self._st_legacy_dx.isChecked()),
            "mangohud":  int(self._st_mangohud.isChecked()),
            "fps_limit": int(self._st_fps_combo.currentData() or 0),
            "gamescope": int(self._st_gamescope.isChecked()),
            "gs_w":      self._st_gs_w.text().strip(),
            "gs_h":      self._st_gs_h.text().strip(),
            "gs_r":      self._st_gs_r.text().strip(),
            "gs_probed": self._st_gs_probed,
            "hdr":       int(self._st_hdr.isChecked()),
            "fsr4_ver":  self._st_fsr4_combo.currentData() or "",
            "opti_dll":  self._st_opti_value(),
            "env":       self._st_env_input.text().strip(),
            "args":      self._st_args_input.text().strip(),
        }

    def _st_split_pasted_line(self, src):
        fields = steam_options.split_paste(
            self._st_env_input.text(), self._st_args_input.text(), in_env=src is self._st_env_input)
        if fields is None:
            return
        new_env, new_args = fields
        for w, v in ((self._st_env_input, new_env), (self._st_args_input, new_args)):
            if w.text() != v:
                w.blockSignals(True)
                w.setText(v)
                w.blockSignals(False)
        self._rebuild_steam_opts()

    def _rebuild_steam_opts(self, *_):
        line = steam_options.build_line(self._steam_opts_state(), lambda: mangohud_fps_cycle()[0])
        self._st_output.setPlainText(line)

    def _on_steam_opts_copy(self):
        """Copy the generated line and confirm it visibly.

        A :pressed rule is not enough on its own here. Press feedback lasts
        exactly as long as the mouse button is held — a few tens of ms — and it
        says "you clicked", not "the clipboard now holds this". For an action
        whose entire result is invisible, the confirmation has to outlive the
        click, so the label reads "Copied" for 1.5s."""
        try:
            _cb = QApplication.clipboard()
            if _cb is None:
                return
            _cb.setText(self._st_output.toPlainText())
        except Exception as e:
            _NAGOLog.session(f"[warn] steam launch-options copy: {e}")
            return
        self._st_copy_btn.setText("Copied")
        self._st_copy_btn.setToolTip(tips.ST_COPIED)

        def _restore():
            # The dialog can be closed inside this 1.5s window. Touching a
            # deleted C++ wrapper raises RuntimeError, which is the check to
            # make here — `sip` is NOT a module-level import in this file (it
            # is pulled in locally at each of the three call sites that need
            # it), so reaching for sip.isdeleted() from a deferred lambda
            # raises NameError instead of guarding anything.
            try:
                self._st_copy_btn.setText("Copy")
                self._st_copy_btn.setToolTip(self._STEAM_OPTS_COPY_TIP)
            except RuntimeError:
                pass

        QTimer.singleShot(1500, _restore)
