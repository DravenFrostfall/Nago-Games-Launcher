"""Appearance, library, tray and artwork preferences."""

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QSlider

from ..config import CARD_WIDTH_MAX, CARD_WIDTH_MIN, DEFAULTS, get_setting
from ..theme import _accent_text, _apply_stylesheet, _t, ACCENT_COLORS, LIGHT_THEMES
from .. import tooltips as tips


class GeneralSettings:
    def _build_general_controls(self):
        self._previewed = False
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(80)
        self._preview_timer.timeout.connect(self._preview_appearance)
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
            accent = _accent_text(self._accent_color)
            if v == DEFAULTS["card_width"]:
                self._card_size_val.setStyleSheet(f"color: {accent}; font-size: 13px; font-weight: 700;")
            else:
                self._card_size_val.setStyleSheet(f"color: {_t('#7e7e88', '#71717a')}; font-size: 13px; font-weight: 400;")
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
        self._controllers_off_chk = self._setting_switch("controllers_off_on_exit", "Controller off after games")
        self._controllers_off_chk.setToolTip(tips.CONTROLLERS_OFF)

        self._tray_on_game_run = self._setting_switch("tray_on_game_run", "Send to tray on launch")
        self._tray_on_close = self._setting_switch("tray_on_close", "Send to tray on close")
        self._tray_on_game_run.setToolTip(tips.TRAY_ON_LAUNCH)
        self._tray_show_on_exit = self._setting_switch("tray_show_on_exit", "Restore on exit")
        self._tray_show_on_exit.setToolTip(tips.TRAY_SHOW_ON_EXIT)
        self._tray_show_on_exit.setEnabled(self._tray_on_game_run.isChecked())
        self._tray_on_game_run.toggled.connect(self._tray_show_on_exit.setEnabled)
        self._tray_on_close.setToolTip(tips.TRAY_ON_CLOSE)
        self._tray_menu_icons = self._setting_switch("tray_menu_icons", "Show icons in tray menu")
        self._tray_menu_icons.setToolTip(tips.TRAY_MENU_ICONS)

        self.key_input = QLineEdit(get_setting("sgdb_key", self.config))
        self.key_input.setObjectName("dlgInput")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)

    def _refresh_swatch_borders(self):
        """Re-apply the accent swatch selection rings. The ring color depends on
        the active theme, so this must run after a theme switch — otherwise the
        selected swatch keeps a stale (e.g. white-on-light) border."""
        sel_brd = "#18181b" if self._selected_theme() in LIGHT_THEMES else "#ffffff"
        for hex_color, btn in self._accent_btns:
            selected = (hex_color == self._accent_color)
            btn.setStyleSheet(
                f"background:{hex_color}; border-radius:5px; border:2px solid "
                f"{sel_brd if selected else 'transparent'};"
            )

    _themes = ("dark", "light", "midnight", "paper")

    def _selected_theme(self):
        if not hasattr(self, "_theme_bar"):
            return get_setting("theme", self.config)
        return self._themes[self._theme_bar.current()]

    def _set_theme(self, cfg):
        value = get_setting("theme", cfg)
        self._theme_bar.setCurrent(self._themes.index(value) if value in self._themes else 0)

    def _pick_accent(self, color: str):
        """Apply accent immediately — persisted only when Save is clicked."""
        self._accent_color = color
        self._refresh_swatch_borders()
        self._preview_timer.start()

    def _preview_appearance(self):
        cfg = dict(self.config, theme=self._selected_theme(), accent_color=self._accent_color)
        _apply_stylesheet(QApplication.instance(), cfg)
        self._refresh_swatch_borders()
        self.v2_restyle()
        self._previewed = True
