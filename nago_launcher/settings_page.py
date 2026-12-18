"""Settings window lifecycle, navigation, save and revert."""

from PyQt6.QtCore import pyqtSignal, QEvent, QTimer
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStackedWidget, QVBoxLayout,
    QWidget,
)

from .config import (
    DEFAULTS, clean_sgdb_key, get_setting, merge_save_config, prepare_prefix_location,
)
from .logs import _NAGOLog
from .theme import _apply_stylesheet
from .icons import ph_icon
from .widgets_base import NAGOCheckBox, NAGOMessageBox, _ElideLabel
from .widgets import (_v2_segbar, _v2_segbar_restyle, add_section, section_pane,
                      NAGOChoiceBar)
from . import tooltips as tips
from .settings.layout import SettingsLayout, ToolActionButton
from .settings.general import GeneralSettings
from .settings.wine import WineSettings
from .settings.runners import RunnerTools
from .settings.gog import GogTools
from .settings.extensions import ExtensionTools


class SettingsPage(SettingsLayout, GeneralSettings, WineSettings, RunnerTools,
                   GogTools, ExtensionTools, QWidget):
    config_saved = pyqtSignal(dict)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self._switches = {}
        self._build()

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

    def _build_tool_controls(self):
        def tool(slot, *, build_tip=False):
            status = _ElideLabel(tooltip=not build_tip)
            status.setFixedHeight(20)
            button = ToolActionButton()
            button.clicked.connect(slot)
            return status, button

        self._umu_ver_pill, self._umu_install_btn = tool(self._on_umu_btn)
        self._wt_ver_pill, self._wt_install_btn = tool(self._install_winetricks)
        self._lud_ver_pill, self._lud_install_btn = tool(self._on_lud_btn)
        self._comet_ver_pill, self._comet_install_btn = tool(self._on_comet_btn)
        self._opti_ver_pill, self._opti_install_btn = tool(self._on_opti_btn)
        self._patcher_ver_pill, self._patcher_install_btn = tool(lambda: self._xt_btn("patcher"), build_tip=True)
        self._asi_ver_pill, self._asi_install_btn = tool(lambda: self._xt_btn("asi"), build_tip=True)

        self._umu_install_btn.setToolTip(tips.update("umu-launcher"))
        self._wt_install_btn.setToolTip(tips.update("Winetricks"))
        self._lud_install_btn.setToolTip(tips.install("Ludusavi"))
        self._comet_install_btn.setToolTip(tips.install("comet"))
        self._opti_install_btn.setToolTip(tips.install("OptiScaler"))
        # Which OptiScaler NAGO downloads and games use. Each channel keeps
        # its own copy, so switching back costs no download. 190 px: the
        # width that fits both labels at 1x and 2x.
        self._opti_channel_bar = NAGOChoiceBar(("Stable", "Nightly"))
        self._set_opti_channel(self.config)
        self._opti_channel_bar.setFixedWidth(190)
        self._opti_channel_bar.setToolTip(tips.OPTI_CHANNEL)
        self._opti_channel_bar.changed.connect(lambda _i: self._refresh_opti_status())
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

        # ── Section bar + one pane ───────────────────────────────────────────
        self._v2_bar, nv = _v2_segbar()
        pane, pv = section_pane()
        self._v2_stack = QStackedWidget()
        pv.addWidget(self._v2_stack)
        outer.addWidget(self._v2_bar, 0)
        outer.addWidget(pane, 1)
        self._v2_nav, self._v2_pages = {}, {}
        self._v2_cur = ""

        sections = (
            ("gen", "palette", "General", self._general_page),
            ("wine", "cpu", "Wine && Proton", lambda: self._wine_page(pane)),
            ("tools", "package", "Tools", self._tools_page),
        )
        for key, icon, label, build in sections:
            self._v2_nav[key], self._v2_pages[key] = add_section(
                nv, self._v2_stack, icon, label, build(), lambda _=False, k=key: self._v2_go(k))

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
            self._theme_bar.restyle()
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
        if pill in (self._patcher_ver_pill, self._asi_ver_pill):
            pill.setToolTip(text)
        pill.setProperty("pillState", state)
        pill.style().unpolish(pill)
        pill.style().polish(pill)
        pill.setFixedHeight(20)
        pill.updateGeometry()

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "_v2_env_scroll", None) or obj is getattr(self, "_env_sb_pane", None):
            if ev.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show,
                             QEvent.Type.Hide):
                QTimer.singleShot(0, self._place_env_sb)
        return super().eventFilter(obj, ev)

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

        self._reset_env_rows(cfg)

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
        self._set_opti_channel(cfg)
        self._refresh_opti_status()
        self._set_theme(cfg)

    def _settings_values(self, prefix_path: str) -> dict:
        """Only collect fields owned by this page. Workers may have updated other keys."""
        return {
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
            "optiscaler_channel": self._opti_channel_value(),
        }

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
        # Saving ends the login flow as far as the watcher is concerned — it
        # never survives a Save, even if the two-minute window has not expired.
        self._disarm_gog_clipboard()
        owned = self._settings_values(prefix_path)
        _channel_was = get_setting("optiscaler_channel", self.config)
        try:
            self.config = merge_save_config(owned)
        except (OSError, ValueError, TypeError) as exc:
            _NAGOLog.session(f"[error] Settings save failed ({type(exc).__name__})")
            NAGOMessageBox.warning(self, "Settings Not Saved",
                                   "Could not save settings. Check disk space and permissions, then retry.")
            return
        self._last_save_ok = True
        self.config_saved.emit(self.config)
        if owned["optiscaler_channel"] != _channel_was:
            self._opti_fetch_channel_if_missing()
