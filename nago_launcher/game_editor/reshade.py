"""The ReShade row in Edit Game → Game."""
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QWidget

from .. import steam_options, tooltips as tips
from ..combos import NAGOComboBox
from ..optiscaler import optiscaler_route
from ..reshade import (
    EDITIONS, LOAD_NAMES, get_reshade_version, make_setting, parse_setting, reshade_plan,
)
from ..widgets_base import NAGOMessageBox, _ElideLabel


class ReShadeField(QWidget):
    """Off / Standard / Add-on, and the file name the game loads it under."""

    def __init__(self, editor):
        super().__init__()
        self._editor = editor
        self._steam = editor.game.get("game_type") == "steam"
        saved = (steam_options.load_options(editor.game.get("steam_opts", ""))[0]["reshade"]
                 if self._steam else editor.game.get("reshade"))
        edition, name = parse_setting(saved if isinstance(saved, str) else "")
        self.edition = NAGOComboBox()
        self.edition.setAccessibleName("ReShade")
        self.edition.addItem("Off", userData="")
        for key, label in EDITIONS.items():
            self.edition.addItem(label, userData=key)
        self.edition.setCurrentIndex(max(0, self.edition.findData(edition)))
        self.edition.setToolTip(tips.RESHADE_STEAM if self._steam else tips.RESHADE)
        self.load_as = NAGOComboBox()
        self.load_as.setAccessibleName("Load ReShade as")
        self.load_as.addItem("Auto", userData="auto")
        for dll in LOAD_NAMES:
            self.load_as.addItem(dll, userData=dll)
        self.load_as.setCurrentIndex(max(0, self.load_as.findData(name)))
        self.load_as.setFixedWidth(170)
        self.load_as.setToolTip(tips.RESHADE_LOAD_AS)
        # Shown in the last card, beside "Game uses:".
        self.hint = _ElideLabel()
        self.hint.setObjectName("fieldHint")
        self.hint.setStyleSheet("color: #fbbf24;")
        self.hint.hide()
        self._hint_card = None

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        for label, combo, stretch in (("ReShade", self.edition, 1), ("Load as", self.load_as, 0)):
            text = QLabel(label)
            text.setObjectName("fieldLabel")
            row.addWidget(text)
            row.addWidget(combo, stretch)

        self._soon = QTimer(self, singleShot=True, interval=0, timeout=self.refresh)
        self._last = self.edition.currentIndex()
        # activated: only a pick by hand, never one made while loading.
        self.edition.activated.connect(self._picked)
        self.edition.currentIndexChanged.connect(self._changed)
        self.load_as.currentIndexChanged.connect(self._changed)
        self.refresh()

    def value(self) -> str:
        return make_setting(self.edition.currentData(), self.load_as.currentData())

    def _picked(self, index: int):
        if self.edition.currentData() == "addon" and index != self._last:
            box = NAGOMessageBox("warning", "ReShade With Add-ons", tips.RESHADE_ADDON_WARNING,
                                 self.window(), buttons=("Use Add-on", "Cancel"),
                                 default_button="Cancel")
            box.exec()
            if box.result_label() != "Use Add-on":
                self.edition.setCurrentIndex(self._last)
        self._last = self.edition.currentIndex()

    def _changed(self, *_):
        self.refresh()
        if self._steam:
            self._editor._rebuild_steam_opts()

    def refresh(self, *_):
        """Say it here when a launch would leave ReShade out."""
        self.load_as.setEnabled(bool(self.edition.currentData()))
        problem = self._problem()
        self.hint.setText(problem)
        self.hint.setVisible(bool(problem))
        if self._hint_card is not None:
            self._hint_card.setVisible(bool(problem))

    def set_hint_card(self, card):
        """The card holds nothing but the hint, so it comes and goes with it."""
        self._hint_card = card
        card.setVisible(bool(self.hint.text()))

    def _problem(self) -> str:
        setting = self.value()
        if not setting:
            return ""
        if not get_reshade_version():
            return "Install ReShade in Settings → Tools first."
        if self._steam:
            return ""       # its exe is only known once Steam starts it
        editor = self._editor
        exe = editor._current_exe_from_ui() or (editor.game.get("exe_path") or "").strip()
        if not exe:
            return ""
        with_opti = bool(editor._opti_on() and
                         optiscaler_route(editor._opti_setting_from_ui())[0] == "nago")
        plan = reshade_plan(dict(editor.game, exe_path=exe), setting,
                            with_optiscaler=with_opti)
        if plan["blocker"] and plan["dll"]:
            return f"ReShade won't load: the game has its own {plan['dll']}."
        return plan["blocker"] and plan["blocker"] + "."

    def follow(self, *signals):
        """Look again once the change behind these signals is done."""
        for signal in signals:
            signal.connect(lambda *_: self._soon.start())
