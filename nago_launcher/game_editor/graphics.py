"""Display, overlay, shader cache, API hints and upscaling."""

import os
import shutil
import subprocess
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QWidget,
)

from ..common import _human_size
from ..logs import _NAGOLog
from ..config import get_setting
from .upscale import MODELS, UpscaleDialog
from ..gog import SYSTEM_WINE_SENTINEL
from ..theme import _t
from ..icons import ph_icon
from ..widgets_base import NAGOCheckBox, NAGOMessageBox
from ..proton_features import legacy_dx_by_default, reads_gstreamer, reads_sdl
from ..tools import _game_shader_cache_dir, _HDRScanWorker, local_proton_build
from ..upscalers import _upscaler_scan_cached, _UpscalerScanBridge, OPTISCALER_DLL_NAMES
from ..optiscaler import (
    ASI_MENU_NAMES, asi_loader_file, make_opti_setting, optipatcher_file, optiscaler_game_ini,
    optiscaler_plan, optiscaler_reset_ini, optiscaler_route, PROTON_OPTISCALER_NAMES,
    proton_supports_optiscaler,
    parse_opti_setting,
)
from ..proton import _resolve_game_folder
from ..processes import _DX_APIS, _DX_RULES
from .. import game_settings
from ..combos import NAGOComboBox, OptiPanesCombo
from ..widgets import _tight_btn, NAGOChoiceBar
from ..game_settings import FpsLimiter
from .. import steam_options, tooltips as tips


class GameGraphics:
    def _build_display_controls(self):
        # ── HDR checkbox ────────────────────────────────────────────────────
        # Append detected monitors to the HDR tooltip after the background scan.
        self._display_prefs = game_settings.DisplayPreferences.from_game(self.game)
        _hdr_enabled = self._display_prefs.hdr
        self._hdr_cb = NAGOCheckBox("Enable HDR")
        self._hdr_cb.setChecked(_hdr_enabled)
        # Base tooltip text — the monitor scan result is appended to this after a
        # scan, so we keep the base around to rebuild the full tooltip each time.
        self._hdr_tooltip_base = tips.HDR
        self._hdr_cb.setToolTip(self._hdr_tooltip_base)

        def _hdr_scan_monitors():
            # Display probes and EDID reads can block for seconds. Keep the parentless
            # worker alive until it finishes, even if Qt destroys the dialog. The result
            # slot handles deleted widgets.
            _worker = _HDRScanWorker()
            _HDRScanWorker._keepalive.add(_worker)

            def _on_done(items):
                _detected = tips.hdr_monitors(list(items or []))
                try:
                    self._hdr_detected = _detected
                    if self._hdr_cb.isEnabled():
                        self._hdr_cb.setToolTip(self._hdr_tooltip_base + "\n\n" + _detected)
                except RuntimeError:
                    # Dialog destroyed mid-scan — drop the result silently.
                    pass

            def _on_finished():
                _HDRScanWorker._keepalive.discard(_worker)

            _worker.result_ready.connect(_on_done)
            _worker.finished.connect(_on_finished)
            _worker.finished.connect(_worker.deleteLater)
            _worker.start()

        def _on_hdr_toggled(enabled: bool):
            self._display_prefs.hdr = enabled
            if enabled:
                _hdr_scan_monitors()
            # HDR requires PROTON_ENABLE_WAYLAND=1 — keep the Wayland checkbox in sync
            self._sync_upscale_conflicts()

        self._hdr_cb.toggled.connect(_on_hdr_toggled)

        # If already enabled on open, populate the tooltip — but defer to the
        # next event loop tick so the dialog paints first. The scan itself now
        # runs on a worker thread, so the dialog stays responsive throughout.
        if _hdr_enabled:
            QTimer.singleShot(0, _hdr_scan_monitors)

        # ── Gamescope checkbox — created here, before _on_type_change fires.
        self._gamescope_installed = bool(shutil.which("gamescope"))
        self._gamescope_cb = NAGOCheckBox("Gamescope")
        self._gamescope_cb.setChecked(self._gamescope_installed and self._display_prefs.gamescope)
        self._gamescope_cb.toggled.connect(self._on_gamescope_toggled)

        self._mangohud_installed = bool(shutil.which("mangohud"))
        # Frame limiter (who caps) and the Overlay switch (MangoHud's HUD)
        # are separate: MangoHud can draw while DXVK/VKD3D-Proton caps.
        # No Off segment: "No FPS cap" in the Limit dropdown is off.
        self._fps_limiter = NAGOChoiceBar(
            ("MangoHud", "Proton"), self._LIMITERS.index(self._display_prefs.fps_limiter))
        self._fps_limiter.changed.connect(self._select_fps_limiter)
        # Labelled "Show": its field caption above says "Overlay" (edit.py),
        # like every other control on that row has a title.
        self._overlay_cb = NAGOCheckBox("Show")
        self._overlay_cb.setChecked(self._mangohud_installed and self._display_prefs.overlay)
        self._overlay_cb.toggled.connect(self._on_overlay_toggled)
        _FPS_LIMITS = [
            (0,   "Unlimited"),
            (30,  "30 FPS"),
            (60,  "60 FPS"),
            (90,  "90 FPS"),
            (120, "120 FPS"),
            (144, "144 FPS"),
            (165, "165 FPS"),
            (240, "240 FPS"),
        ]
        self._fps_limit_combo = NAGOComboBox()
        self._fps_limit_combo.setObjectName("dlgCombo")
        for _fv, _fl in _FPS_LIMITS:
            self._fps_limit_combo.addItem(_fl, userData=_fv)
        _saved_fps = int((self.game.get("fps_limit", 0) if self.game else 0) or 0)
        for _i in range(self._fps_limit_combo.count()):
            if self._fps_limit_combo.itemData(_i) == _saved_fps:
                self._fps_limit_combo.setCurrentIndex(_i)
                break
        for widget in (self._hdr_cb, self._gamescope_cb, self._fps_limiter,
                       self._overlay_cb, self._fps_limit_combo):
            widget.setParent(self._park)

    # _fps_limiter's segments, in order.
    _LIMITERS = (FpsLimiter.MANGOHUD, FpsLimiter.PROTON)

    def _limiter_button(self, limiter):
        return self._fps_limiter.button(self._LIMITERS.index(limiter))

    def _limiter(self):
        return self._LIMITERS[self._fps_limiter.current()]

    def _select_fps_limiter(self, index):
        self._display_prefs.fps_limiter = self._LIMITERS[index]
        self._sync_mangohud_state()
        self._v2_refresh_status()

    def _on_overlay_toggled(self, on):
        self._display_prefs.overlay = on

    # _opti_mode's segments.
    _OPTI_OFF, _OPTI_NAGO, _OPTI_PROTON = 0, 1, 2

    def _opti_on(self) -> bool:
        m = getattr(self, "_opti_mode", None)
        return m is not None and m.isEnabled() and m.current() != self._OPTI_OFF

    def _opti_proton(self) -> bool:
        return self._opti_on() and self._opti_mode.current() == self._OPTI_PROTON

    def _on_opti_mode(self, _i: int = 0) -> None:
        """Proton's package only has a few names and no ASI loader: moving to
        Proton swaps an unsupported pick for dxgi.dll, and moving back to NAGO
        puts the earlier pick back."""
        combo = self._opti_dll_combo
        cur = combo.currentData() or ""
        if self._opti_mode.current() == self._OPTI_PROTON:
            if cur not in PROTON_OPTISCALER_NAMES:
                self._opti_nago_pick = cur
                combo.setCurrentIndex(max(0, combo.findData("dxgi.dll")))
        elif self._opti_nago_pick is not None:
            if self._opti_mode.current() == self._OPTI_NAGO:
                combo.setCurrentIndex(max(0, combo.findData(self._opti_nago_pick)))
            self._opti_nago_pick = None
        self._refresh_opti_dll_states()

    def _opti_system_wine(self) -> bool:
        return (self.proton_selector.selected_path() or get_setting("default_proton")) == SYSTEM_WINE_SENTINEL

    def _opti_proton_build(self) -> str:
        """Folder of the Proton build this game would run, for the support
        check. umu's auto choices map to the newest one umu has installed;
        '' when it can't tell (nothing installed yet, System Wine)."""
        sel = getattr(self, "proton_selector", None)
        return local_proton_build((sel.selected_path() if sel is not None else "")
                                  or get_setting("default_proton") or "")

    def _on_legacy_dx_toggled(self, on):
        """Matching what the build does by itself stores 0, so the game keeps
        following its Proton build. See launch_options.LEGACY_DX_ENV."""
        by_default = bool(legacy_dx_by_default(self._opti_proton_build()))
        self._legacy_dx_wanted = 0 if on == by_default else (1 if on else -1)

    def _sync_build_fixes(self):
        """Fixes that depend on what the chosen Proton build supports. Showing
        one as off or unavailable never changes what was saved."""
        build = self._opti_proton_build()
        applies = self.type_combo.currentData() in ("proton", "gog")
        by_default = bool(legacy_dx_by_default(build))
        has_gst, has_sdl = reads_gstreamer(build) is not False, reads_sdl(build) is not False
        wanted = self._legacy_dx_wanted
        for control, checked, supported, desc, tip in (
            (self._use_gstreamer_cb, self._gstreamer_wanted, has_gst, "Fixes black videos",
             tips.GSTREAMER if has_gst else tips.GSTREAMER_MISSING),
            (self._sdl_cb, self._sdl_wanted, has_sdl, "Fixes gamepads",
             tips.SDL if has_sdl else tips.SDL_MISSING),
            (self._legacy_dx_cb, wanted > 0 or (wanted == 0 and by_default), True,
             "For DirectX 3 to 8", tips.LEGACY_DX_DEFAULT if by_default else tips.LEGACY_DX),
        ):
            previous = control.blockSignals(True)
            try:
                control.setChecked(checked and supported)
            finally:
                control.blockSignals(previous)
            control.setEnabled(applies and supported)
            control.setToolTip(tip)
            control.setDescription(desc if supported else "Not in this Proton")

    def _build_optiscaler_controls(self):
        # ── In-game upscaling (FSR4 / OptiScaler) — Proton/GOG ───────────
        # Detected upscaler line (filled by the off-thread FSR scan).
        self._fsr_detect_lbl = QLabel("")
        self._fsr_detect_lbl.setObjectName("fieldHint")
        self._fsr_detect_lbl.setVisible(False)

        _saved_fsr4 = (self.game.get("fsr4_upgrade", "") if self.game else "") or ""
        self._fsr4_cb = NAGOCheckBox("FSR4 Upgrade")
        self._fsr4_cb.setChecked(bool(_saved_fsr4))
        self._fsr4_cb.setToolTip(
            tips.FSR4
        )

        # PROTON_FSR4_UPGRADE=1 lets Proton choose a supported DLL. An explicit
        # environment value takes precedence. Some CachyOS builds reject pinned versions.

        _saved_opti = (self.game.get("optiscaler_dll", "") if self.game else "") or ""
        steam = self.game.get("game_type") == "steam"
        if steam:
            _saved_opti = self._st_saved_opti
        _opti_opt = parse_opti_setting(_saved_opti)
        # Off / NAGO's copy / Proton's copy, per game. Proton's affects the
        # entire prefix, including launchers. Support depends on the build:
        # CachyOS and GE-Proton 11-6 parse PROTON_USE_OPTISCALER, while
        # GE-Proton 10-14 and UMU-Proton lack it.
        self._opti_mode = NAGOChoiceBar(
            ("Off", "NAGO", "Proton"),
            0 if not _saved_opti else (self._OPTI_PROTON if _opti_opt["proton"] else self._OPTI_NAGO))
        self._opti_mode.setToolTip(tips.ST_OPTI if steam else tips.OPTISCALER)

        # How OptiScaler gets loaded: one dropdown with the same two-pane
        # popup as Proton's — DLL names on one side, ASI loader names on the
        # other. As a DLL, OptiScaler itself goes in under the name; through
        # an ASI loader, Ultimate ASI Loader goes in under it and loads
        # OptiScaler.asi. Item data is the stored setting minus OptiPatcher:
        # "winmm.dll", "asi:auto", "asi:dinput8.dll".
        self._opti_dll_combo = OptiPanesCombo()
        self._opti_dll_combo.setObjectName("dlgCombo")
        for _dll in OPTISCALER_DLL_NAMES:
            self._opti_dll_combo.addItem(_dll, userData=_dll)
        _asi_menu = ["auto"] + list(ASI_MENU_NAMES)
        if _opti_opt["loader"] and _opti_opt["loader"] not in _asi_menu:
            _asi_menu.append(_opti_opt["loader"])     # an older pick stays visible
        for _dll in _asi_menu:
            self._opti_dll_combo.addItem("ASI loader: " + ("Auto" if _dll == "auto" else _dll),
                                         userData="asi:" + _dll)
        self._opti_dll_combo.setToolTip(tips.OPTI_METHOD)
        _i = self._opti_dll_combo.findData(
            "asi:" + (_opti_opt["loader"] or "auto") if _opti_opt["method"] == "asi"
            else (_opti_opt["dll"] or "dxgi.dll"))
        self._opti_dll_combo.setCurrentIndex(max(0, _i))

        self._opti_patcher_cb = NAGOCheckBox("OptiPatcher")
        self._opti_patcher_cb.setChecked(bool(_opti_opt["patcher"]))
        self._opti_patcher_cb.setToolTip(
            tips.OPTIPATCHER)

        # The game's saved OptiScaler.ini — what the in-game menu changes.
        # Icon buttons beside the dropdown, so they cost no row of their own.
        self._opti_ini_edit_btn = QPushButton(" Edit ini")
        self._opti_ini_edit_btn.setIcon(ph_icon("note-pencil", 18))
        self._opti_ini_edit_btn.setObjectName("secondary")
        self._opti_ini_edit_btn.setFixedHeight(34)
        self._opti_ini_edit_btn.setToolTip(
            tips.OPTI_INI_EDIT)
        self._opti_ini_edit_btn.clicked.connect(self._on_opti_ini_edit)
        self._opti_ini_reset_btn = QPushButton(" Reset")
        self._opti_ini_reset_btn.setIcon(ph_icon("arrows-counter-clockwise", 18))
        self._opti_ini_reset_btn.setObjectName("secondary")
        self._opti_ini_reset_btn.setFixedHeight(34)
        self._opti_ini_reset_btn.setToolTip(
            tips.OPTI_INI_RESET)
        self._opti_ini_reset_btn.clicked.connect(self._on_opti_ini_reset)

        # Shadow warning — hidden unless _refresh_opti_dll_states() finds a
        # same-named DLL sitting next to the game exe. Word-wrapped: the path
        # is not shown but the message can still exceed one line at narrow
        # dialog widths.
        self._opti_warn_lbl = QLabel("")
        self._opti_warn_lbl.setObjectName("fieldHint")
        self._opti_warn_lbl.setWordWrap(True)
        self._opti_warn_lbl.setStyleSheet("color: #fbbf24;")
        self._opti_warn_lbl.setVisible(False)
        for _w in (self._fsr_detect_lbl, self._fsr4_cb, self._opti_mode,
                   self._opti_dll_combo,
                   self._opti_patcher_cb, self._opti_ini_edit_btn,
                   self._opti_ini_reset_btn, self._opti_warn_lbl):
            _w.setParent(self._park)

        # Upscaler line: scanned once on open, off the UI thread.
        if self.game and self.game.get("id"):
            QTimer.singleShot(0, self._run_fsr_scan)
        self._opti_nago_pick = None     # NAGO's load method while Proton is picked
        self._opti_mode.changed.connect(self._on_opti_mode)
        self.proton_selector.combo.currentIndexChanged.connect(
            lambda _i: self._refresh_opti_dll_states())
        self._opti_dll_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_opti_dll_states())
        self._opti_patcher_cb.toggled.connect(
            lambda _c: self._refresh_opti_dll_states())

        if steam:
            def changed(*_):
                self._st_auto = False
                self._rebuild_steam_opts()
            self._st_env_input.textChanged.connect(lambda _: self._refresh_opti_dll_states())
            self._opti_mode.changed.connect(changed)
            self._opti_dll_combo.currentIndexChanged.connect(changed)
            self._opti_patcher_cb.toggled.connect(self._rebuild_steam_opts)
            self._rebuild_steam_opts()

        # Scan once on dialog open if FSR4 was already saved for this game.
        if self.game and self._fsr4_cb.isChecked():
            QTimer.singleShot(0, self._run_fsr_scan)
        # Availability greying + shadow check. Deferred like the FSR scan: both
        # read self.game/exe_path, and _on_type_change fires during Edit init
        # and would otherwise race this.
        # Always, Add included: it's also what greys the picker, OptiPatcher
        # and the ini buttons while OptiScaler is off.
        QTimer.singleShot(0, self._refresh_opti_dll_states)

    def _build_upscale_controls(self):
        # ── rt-upscaler (not for Steam or tools) ──────────────────────────
        self._upscale_installed = bool(shutil.which("upscale"))
        _upscale_enabled = self._upscale_installed and self._display_prefs.upscale
        self._upscale_cb = NAGOCheckBox("rt-upscaler")
        self._upscale_cb.setChecked(_upscale_enabled)
        self._upscale_cb.setEnabled(self._upscale_installed)
        self._upscale_cb.setToolTip(tips.UPSCALE if self._upscale_installed else tips.UPSCALE_MISSING)

        model = self.game.get("upscale_model")
        self._upscale_model = model if model in MODELS else "fast"
        self._upscale_crop = self.game.get("upscale_crop") or ""
        self._upscale_cb.setParent(self._park)

        # Upscaling forces XWayland, so the Wayland toggle can't apply while it's on —
        # keep the UI honest by syncing the Wayland box whenever upscaling changes.
        self._upscale_cb.toggled.connect(self._on_upscale_toggled)

    def _configure_upscale(self):
        dialog = UpscaleDialog(self, self._upscale_model, self._upscale_crop)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self._upscale_model, self._upscale_crop = dialog.values()

    # ── Shader cache row (Game tab) ──
    def _build_shader_cache_row(self) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        # Button left, like Browse… / Open folder above it; the size after it
        # in body text so it reads at a glance.
        self._sc_btn = QPushButton("Clear cache")
        self._sc_btn.setObjectName("secondary")
        _tight_btn(self._sc_btn, 32)
        self._sc_btn.setEnabled(False)
        self._sc_btn.clicked.connect(self._clear_shader_cache)
        h.addWidget(self._sc_btn)
        self._sc_lbl = QLabel("Measuring…")
        self._sc_lbl.setStyleSheet(f"color: {_t('#d4d4d8', '#3f3f46')}; font-size: 14px; "
                                   "background: transparent;")
        h.addSpacing(4)
        h.addWidget(self._sc_lbl, 1)
        # Hovering the size (or the row around it) shows where the cache lives.
        _where = str(_game_shader_cache_dir(self.game.get("id")))
        self._sc_lbl.setToolTip(_where)
        w.setToolTip(_where)
        self._sc_size_ready.connect(self._on_sc_size)
        self._measure_shader_cache()
        return w

    def _measure_shader_cache(self):
        d = _game_shader_cache_dir(self.game.get("id"))

        def run():
            total = -1
            try:
                if d.is_dir():
                    total = 0
                    for root, _dirs, files in os.walk(d):
                        for f in files:
                            try:
                                total += os.lstat(os.path.join(root, f)).st_size
                            except OSError:
                                pass
            except OSError:
                total = -1
            try:
                self._sc_size_ready.emit(total)
            except RuntimeError:
                pass        # dialog closed meanwhile
        threading.Thread(target=run, name="nago-sc-size", daemon=True).start()

    def _on_sc_size(self, total: int):
        try:
            if total <= 0:
                self._sc_lbl.setText("Empty · built as the game runs")
                self._sc_btn.setEnabled(False)
                self._sc_btn.setToolTip("")
                return
            self._sc_lbl.setText(_human_size(total))
            running = self._game_running_here()
            self._sc_btn.setEnabled(not running)
            self._sc_btn.setToolTip(tips.SHADERS_CLOSE_GAME if running else tips.SHADERS_CLEAR)
        except RuntimeError:
            pass

    def _clear_shader_cache(self):
        if self._game_running_here():
            return
        d = _game_shader_cache_dir(self.game.get("id"))
        try:
            shutil.rmtree(d)
        except FileNotFoundError:
            pass
        except OSError as e:
            self._sc_lbl.setText(f"Couldn't clear it: {e.strerror or e}")
            return
        _NAGOLog.session(f"[shader cache] cleared for {self.game.get('name', '')}: {d}")
        self._sc_lbl.setText("Cleared · rebuilt on the next launch")
        self._sc_btn.setEnabled(False)
        self._sc_btn.setToolTip("")

    def _dx_hint_label(self, is_tool: bool) -> "QLabel | None":
        """"Game uses: DirectX 12 | Vulkan" — every graphics API the running
        game was seen rendering with (LaunchController._dx_arm), in grey, with the
        one from its last session in colour. Says it isn't known while nothing
        was seen yet, or the list was built by older detection rules (it
        starts over on the next run): a card that comes and goes looked
        broken (owner). None for tools and native games."""
        import html
        g = self.game or {}
        seen = [k for k in (g.get("dx_seen") or "").split(",") if k]
        if (is_tool or
                (g.get("game_type") or "").lower() not in ("proton", "gog", "steam")):
            return None
        if (g.get("dx_key") or "").split(":")[0] != _DX_RULES:
            seen = []
        # A list from before dx_last existed is one session's answer — so it
        # IS the last one.
        last = {k for k in (g.get("dx_last") or "").split(",") if k} or set(seen)
        # The last-used API keeps its own colour: every DirectX one light
        # blue, Vulkan its Khronos red (#a41e22 on light; lifted on dark so it
        # stays readable), OpenGL orange. "OpenGL or Vulkan" is neutral —
        # it's undecided. The rest are the label grey.
        _dx = _t("#38bdf8", "#0369a1")
        colour = {k: _dx for k in ("dx12", "dx11", "dx10", "dx9", "dx8",
                                   "d3d7", "dd2d", "dx7")}
        colour.update({"vk":   _t("#f0565b", "#a41e22"),
                       "gl":   _t("#fb923c", "#c2410c"),
                       "glvk": _t("#d4d4d8", "#3f3f46")})
        _grey = _t("#7e7e88", "#71717a")
        sep = f'<span style="color:{_t("#52525b", "#a1a1aa")};"> | </span>'
        head = f'<span style="color:{_grey};">Game uses:&nbsp;&nbsp;</span>'
        body = sep.join(
            f'<span style="color:{colour[k] if k in last else _grey};">{html.escape(n)}</span>'
            for k, n in _DX_APIS if k in seen)
        if not body:
            body = f'<span style="color:{_grey};">not known yet, play it once</span>'
        lbl = QLabel()
        lbl.setObjectName("fieldHint")
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setStyleSheet("font-size: 13px;")       # same as "Game supports:"
        lbl.setWordWrap(True)
        lbl.setText(head + body)
        if "dx7" in seen:
            tip = tips.GAME_USES_DX7
        elif "dd2d" in seen:
            tip = tips.GAME_USES_DD2D
        else:
            tip = tips.GAME_USES
        lbl.setToolTip(tip)
        return lbl

    def _on_gamescope_toggled(self, on):
        self._display_prefs.gamescope = on
        self._sync_upscale_conflicts()

    def _on_upscale_toggled(self, on):
        self._display_prefs.upscale = on
        # A tool may have been installed while the dialog was open.
        self._gamescope_installed = bool(shutil.which("gamescope"))
        self._sync_upscale_conflicts()

    def _sync_upscale_conflicts(self):
        wine = self.proton_selector.selected_path() == SYSTEM_WINE_SENTINEL
        state = self._display_prefs.resolve(
            self.type_combo.currentData(), gamescope_installed=self._gamescope_installed,
            upscale_installed=self._upscale_installed, system_wine=wine)
        # Rendering a constraint must never feed back into the stored preference.
        for control, checked in ((self._use_wayland_cb, state.wayland),
                                 (self._hdr_cb, state.hdr),
                                 (self._gamescope_cb, state.gamescope)):
            previous = control.blockSignals(True)
            try:
                control.setChecked(checked)
            finally:
                control.blockSignals(previous)

        blocked = state.blocked_by_upscale
        for control, tooltip in self._wine_gated_toggles:
            control.setEnabled(state.proton_options_enabled)
            control.setToolTip(tips.WINE_ONLY_PROTON if wine else tooltip)
        self._use_wayland_cb.setEnabled(state.wayland_enabled)
        self._use_wayland_cb.setToolTip(
            tips.WAYLAND_UPSCALER if blocked else
            tips.WAYLAND_FORCED_BY_HDR if state.requires_wayland else tips.WAYLAND)
        self._gamescope_cb.setEnabled(state.gamescope_enabled)
        self._gamescope_cb.setToolTip(
            tips.GAMESCOPE_MISSING if not self._gamescope_installed else
            tips.GAMESCOPE_UPSCALER if blocked else tips.GAMESCOPE)
        self._hdr_cb.setEnabled(state.hdr_enabled)
        hdr_tip = self._hdr_tooltip_base
        if getattr(self, "_hdr_detected", ""):
            hdr_tip += "\n\n" + self._hdr_detected
        self._hdr_cb.setToolTip(tips.WINE_ONLY_PROTON if wine else
                                tips.HDR_UPSCALER if blocked else hdr_tip)

    _MH_DESC_ON = "Overlay on"
    _MH_DESC_OFF = "Overlay off"
    _MH_DESC_CAPPED = "On · Capped"
    _MH_DESC_HIDDEN = "Hidden · Capped"

    def _sync_mh_desc(self):
        """The Steam launch-options generator has its own MangoHud switch."""
        cb = getattr(self, "_st_mangohud", None)
        if not getattr(cb, "_switch", False):
            return
        capped = bool(self._st_fps_combo.currentData()) and self._st_fps_combo.isEnabled()
        if cb.isChecked():
            want = self._MH_DESC_CAPPED if capped else self._MH_DESC_ON
        else:
            want = self._MH_DESC_HIDDEN if capped else self._MH_DESC_OFF
        cb.setDescription(want)

    def _sync_mangohud_state(self, kind: str | None = None):
        """Keep the saved mode and limit when a runner becomes unavailable."""
        kind = kind or self.type_combo.currentData()
        bar, combo, sw = self._fps_limiter, self._fps_limit_combo, self._overlay_cb
        pg = kind in ("proton", "gog")
        for w in (combo, sw):
            w.setVisible(kind != "steam")
        # Only Proton entries have a choice to make: elsewhere MangoHud is
        # the one limiter, so the bar hides rather than show one button.
        bar.setVisible(pg)
        # MangoHud's LD_PRELOAD can hang NW.js at startup even with dlsym
        # off, and NW.js has no DXVK to cap in: everything greys out.
        nwjs = self._use_nwjs_cb.isChecked()
        bar.setEnabled(not nwjs)
        mh = self._limiter_button(FpsLimiter.MANGOHUD)
        mh.setEnabled(self._mangohud_installed)
        mh.setToolTip(tips.MANGOHUD if self._mangohud_installed else tips.MANGOHUD_MISSING)
        sw.setEnabled(self._mangohud_installed and not nwjs)
        sw.setToolTip(tips.NWJS_NO_MANGOHUD if nwjs else
                      tips.OVERLAY if self._mangohud_installed else tips.MANGOHUD_MISSING)

        wine = self.proton_selector.selected_path() == SYSTEM_WINE_SENTINEL
        proton = self._limiter_button(FpsLimiter.PROTON)
        proton.setEnabled(pg and not wine and not self._use_wined3d_cb.isChecked())
        proton.setToolTip(tips.PROTON_FPS if proton.isEnabled() else tips.PROTON_FPS_UNAVAILABLE)
        # A Proton choice that can't apply here falls back to MangoHud's cap.
        use_proton = proton.isEnabled() and self._limiter() == FpsLimiter.PROTON
        combo.setEnabled(not nwjs and (use_proton or self._mangohud_installed))
        combo.setToolTip(tips.NWJS_NO_MANGOHUD if nwjs else
                         tips.PROTON_FPS_LIMIT if use_proton else
                         tips.FPS_LIMIT if self._mangohud_installed else tips.MANGOHUD_MISSING)

    # ── FSR version detection ──────────────────────────────────────────────


    def _run_fsr_scan(self) -> None:
        """Scan the game's files for upscaler DLLs in a background thread and
        show the result in the Display footer for Proton, GOG and Steam."""
        # Native games and utilities have no support card.
        if not hasattr(self, "_support_card") or not self.game or not self.game.get("id"):
            return
        gt = (self.game.get("game_type") or "").lower()
        install_dir = (self.game.get("install_dir") or "").strip()
        extra = []
        if gt == "steam":
            # exe_path holds the app ID. Folder: the saved install_dir (set
            # from the appmanifest when the entry was added), else resolved
            # from the appmanifest now. The appmanifest itself is watched
            # as the update signal.
            appid = (self.game.get("exe_path") or "").strip()
            if not (install_dir and Path(install_dir).is_dir()):
                install_dir = _resolve_game_folder(self.game)
            if not install_dir or not Path(install_dir).is_dir():
                self._support_card.hide()
                return
            exe = ""
            _man = Path(install_dir).parent.parent / f"appmanifest_{appid}.acf"
            if appid and _man.is_file():
                extra.append(str(_man))
        else:
            exe = ""
            if hasattr(self, "exe_input"):
                exe = self.exe_input.text().strip()
            exe = exe or (self.game.get("exe_path") or "").strip()
            if gt not in ("proton", "gog") or not exe or not Path(exe).exists():
                self._support_card.hide()
                return
        gid = self.game.get("id")
        token = object()
        self._fsr_scan_token = token
        bridge = getattr(self, "_fsr_bridge", None)
        if bridge is None:
            bridge = self._fsr_bridge = _UpscalerScanBridge(self)
            bridge.done.connect(self._on_fsr_scan_done)

        def _work():
            try:
                res = _upscaler_scan_cached(gid, exe, install_dir=install_dir,
                                            extra_watch=extra)
            except Exception as e:
                _NAGOLog.session(f"[upscaler] scan failed for {exe}: {e}")
                res = []
            try:
                bridge.done.emit(token, res)
            except RuntimeError:
                pass        # dialog closed while scanning
        threading.Thread(target=_work, daemon=True).start()

    def _on_fsr_scan_done(self, token, res) -> None:
        import html
        if token is not getattr(self, "_fsr_scan_token", None):
            return          # a newer scan (exe changed) is in flight
        lbl = getattr(self, "_fsr_detect_lbl", None)
        if lbl is None:
            return
        # Only the technology name is coloured, in its brand's colour (AMD
        # red, NVIDIA green, Intel blue; OptiScaler amber as the one warning);
        # versions and extras stay neutral so the line reads as information,
        # not status. The old green "upgrade relevant" highlight is gone — the
        # text itself says when the FSR 4 upgrade applies.
        brand = {"FSR": _t("#f05454", "#d42a2a"),
                 "DLSS": _t("#76b900", "#4f8a00"),
                 "XeSS": _t("#3b9cff", "#0068b5"),
                 "OptiScaler": _t("#fbbf24", "#92400e")}
        plain = _t("#a1a1aa", "#52525b")
        sep = f'<span style="color:{_t("#52525b", "#a1a1aa")};"> | </span>'
        head = f'<span style="color:{plain}; font-weight:600;">Game support</span>{sep}'

        def _frag(text):
            name, _sp, rest = text.partition(" ")
            if name in brand:
                out = f'<span style="color:{brand[name]};">{html.escape(name)}</span>'
                if rest:
                    out += f'<span style="color:{plain};">&nbsp;{html.escape(rest)}</span>'
                return out
            return f'<span style="color:{plain};">{html.escape(text)}</span>'

        body = sep.join(_frag(text) for text, _tone in res) if res else _frag("No built-in upscalers found")
        lbl.setText(head + body)
        self._support_card.show()

    def _opti_setting_from_ui(self) -> str:
        """The optiscaler_dll value the controls stand for ('' when off)."""
        m = getattr(self, "_opti_mode", None)
        if m is None or m.current() == self._OPTI_OFF:
            return ""
        proton = m.current() == self._OPTI_PROTON
        sel = self._opti_dll_combo.currentData() or "dxgi.dll"
        # Proton's copy can't load OptiPatcher: not saved with it, so its
        # launches don't warn about it every time.
        patcher = self._opti_patcher_cb.isChecked() and not proton
        if sel.startswith("asi:"):
            return make_opti_setting("asi", "", sel[4:] or "auto", patcher, proton)
        return make_opti_setting("dll", sel, "auto", patcher, proton)

    def _opti_plan_from_ui(self) -> "dict | None":
        # Steam supplies the actual executable only at launch. Its App ID
        # must never be treated as a path relative to NAGO's working directory.
        if not self.game or self.game.get("game_type") == "steam":
            return None
        exe = (self._current_exe_from_ui() if hasattr(self, "_current_exe_from_ui")
               else "") or (self.game.get("exe_path") or "").strip()
        setting = self._opti_setting_from_ui()
        if not (exe and setting):
            return None
        try:
            return optiscaler_plan(dict(self.game, exe_path=exe), setting)
        except Exception:
            return None

    def _opti_override_name(self) -> str:
        """The DLL name (no '.dll') OptiScaler's run adds to WINEDLLOVERRIDES:
        OptiScaler's own name, or the ASI loader's."""
        sel = self._opti_dll_combo.currentData() or ""
        if not sel.startswith("asi:"):
            return sel[:-4] if sel.endswith(".dll") else ""
        plan = self._opti_plan_from_ui()
        want = sel[4:] or "auto"
        name = (plan or {}).get("loader") or (want if want != "auto" else "dinput8.dll")
        return name[:-4] if name else ""

    def _refresh_opti_dll_states(self) -> None:
        """The lines under OptiScaler's picker: what a launch would do (ASI
        loader found / NAGO's goes in as …), and warnings — not installed yet,
        or the game folder already has a file of that name (NAGO never
        replaces a game's own file, so OptiScaler would be skipped)."""
        combo = getattr(self, "_opti_dll_combo", None)
        lbl = getattr(self, "_opti_warn_lbl", None)
        mode = getattr(self, "_opti_mode", None)
        if combo is None or lbl is None or mode is None:
            return
        on = mode.current() != self._OPTI_OFF
        proton = mode.current() == self._OPTI_PROTON
        asi = (combo.currentData() or "").startswith("asi:")
        # Proton's copy: only its own names in the picker, and none of the
        # NAGO-only parts (OptiPatcher, this game's saved ini).
        combo.proton_names = PROTON_OPTISCALER_NAMES if proton else None
        # Keep a saved Proton selection checked so saving under Wine preserves it.
        steam = self.game.get("game_type") == "steam"
        wine = not steam and self._opti_system_wine()
        mode.button(self._OPTI_PROTON).setEnabled(not wine)
        combo.setEnabled(on and not (wine and proton))
        self._opti_patcher_cb.setEnabled(on and not proton)
        has_id = bool(self.game and self.game.get("id"))
        for b in (self._opti_ini_edit_btn, self._opti_ini_reset_btn):
            b.setEnabled(on and not proton and has_id)
        msg = ""
        route, why = optiscaler_route(self._opti_setting_from_ui(), system_wine=wine)
        if steam and on:
            if not proton and steam_options.proton_enabled(self._st_env_input.own_text()):
                msg = "Remove PROTON_USE_OPTISCALER from Launch → Environment variables to use NAGO mode."
            elif proton:
                msg = "Requires a compatible Proton build selected in Steam."
            elif route != "nago":
                msg = "Install OptiScaler in Settings → Tools before using NAGO mode."
            elif asi and asi_loader_file() is None:
                msg = "Install Ultimate ASI Loader in Settings → Tools unless the game already has one."
            elif self._opti_patcher_cb.isChecked() and optipatcher_file() is None:
                msg = "Install OptiPatcher in Settings → Tools to enable the plugin."
            else:
                msg = "Save and paste the generated line into Steam Launch Options. Use only with compatible games."
        elif on and route == "off":
            msg = why
        elif on and route == "proton" and proton_supports_optiscaler(self._opti_proton_build()) is False:
            # The game's Proton build doesn't read what NAGO sets: Proton's
            # OptiScaler would silently not load. Picked or as the fallback.
            msg = ("This Proton build doesn't support Proton's OptiScaler, so it won't load. "
                   "Use GE-Proton 11+ or Proton-CachyOS (Proton tab)"
                   + (", or pick NAGO." if proton else ", or download NAGO's in Settings → Tools."))
        elif proton:
            msg = ""        # picked on purpose; the tooltip says what it means
        elif on and route == "proton":
            # NAGO picked but nothing downloaded: Proton's is the fallback.
            # The controls stay usable — they apply once NAGO's is in.
            lost = []
            if asi:
                lost.append("ASI (dxgi.dll used)")
            elif (combo.currentData() or "") not in PROTON_OPTISCALER_NAMES:
                lost.append(f"{combo.currentData()} (dxgi.dll used)")
            if self._opti_patcher_cb.isChecked():
                lost.append("OptiPatcher")
            msg = ("NAGO's OptiScaler isn't downloaded (Settings → Tools), so Proton's "
                   "is used: prefix-wide, launchers too."
                   + (f" Skipped: {', '.join(lost)}." if lost else ""))
        elif on:
            plan = self._opti_plan_from_ui()
            if plan:
                if plan.get("blocker"):
                    msg = (f"{plan['blocker']}, so OptiScaler would be skipped. "
                           f"Pick a different name, or remove that file.")
                elif asi and not plan.get("own_loader") and asi_loader_file() is None:
                    msg = ("Ultimate ASI Loader isn't installed yet — Settings → "
                           "Tools → Ultimate ASI Loader.")
            if not msg and self._opti_patcher_cb.isChecked() and optipatcher_file() is None:
                msg = ("OptiPatcher isn't installed yet — Settings → Tools → "
                       "OptiPatcher. It's skipped until then.")
        lbl.setText(msg)
        lbl.setVisible(bool(msg))
        if hasattr(self, "_opti_divider"):
            self._opti_divider.setVisible(not msg)

    def _opti_game_id(self):
        if self.game.get("game_type") == "steam" and self.game.get("steam_opti_id"):
            return self.game["steam_opti_id"]
        return self.game.get("id")

    def _on_opti_ini_edit(self) -> None:
        gid = self._opti_game_id()
        if not gid:
            return
        ini = optiscaler_game_ini(gid)
        if ini is None:
            NAGOMessageBox.warning(self, "OptiScaler", "Install OptiScaler first — "
                                   "Settings → Tools → OptiScaler.")
            return
        try:
            subprocess.Popen(["xdg-open", str(ini)])
        except OSError as e:
            NAGOMessageBox.warning(self, "OptiScaler", f"Couldn't open {ini}:\n{e}")

    def _on_opti_ini_reset(self) -> None:
        gid = self._opti_game_id()
        if not gid:
            return
        if NAGOMessageBox.question(
                self, "Reset OptiScaler settings",
                "Forget this game's OptiScaler settings? The next run starts "
                "from OptiScaler's defaults.") != QMessageBox.StandardButton.Yes:
            return
        err = optiscaler_reset_ini(gid)
        if err:
            NAGOMessageBox.warning(self, "OptiScaler", err)
