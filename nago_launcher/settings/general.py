"""Appearance, library, tray and artwork preferences."""

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QSlider

from ..config import CARD_WIDTH_MAX, CARD_WIDTH_MIN, DEFAULTS, get_setting
from ..theme import _apply_stylesheet, _t, ACCENT_COLORS
from .. import tooltips as tips


class GeneralSettings:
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
        sel_brd = "#18181b" if get_setting("theme", self.config) == "light" else "#ffffff"
        for hex_color, btn in self._accent_btns:
            selected = (hex_color == self._accent_color)
            btn.setStyleSheet(
                f"background:{hex_color}; border-radius:5px; border:2px solid "
                f"{sel_brd if selected else 'transparent'};"
            )

    def _set_theme(self, cfg):
        self._theme_bar.setCurrent(1 if get_setting("theme", cfg) == "light" else 0)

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
