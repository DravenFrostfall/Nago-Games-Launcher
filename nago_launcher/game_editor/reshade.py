"""The ReShade row in Edit Game → Game."""
import html
import re

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .. import steam_options, tooltips as tips
from ..combos import NAGOComboBox
from ..optiscaler import (
    optiscaler_blocker, optiscaler_route, proton_optiscaler_pick, proton_supports_optiscaler,
)
from ..reshade import (
    EDITIONS, LOAD_NAMES, auto_name, get_reshade_version, make_setting, parse_setting, reshade_plan,
    unsupported_last,
)
from ..theme import _t
from ..widgets_base import _ElideLabel


class _HintLabel(_ElideLabel):
    """Normal text, with files, versions and settings picked out (owner)."""
    _MARK = re.compile(r"[\w.-]+\.dll|ReShade \d[\d.]*\d(?: with add-on support)?"
                       r"|Settings → Tools|NAGO|Vulkan|DirectX \d+|[Aa]nti-cheat can ban you")

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setStyleSheet(f"color: {_t('#e4e4e7', '#27272a')};")

    def _elide(self):
        shown = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(0, self.width()))
        colour, out, at = _t("#fbbf24", "#b45309"), "", 0
        for m in self._MARK.finditer(shown):
            out += (html.escape(shown[at:m.start()])
                    + f'<span style="color:{colour};">{html.escape(m[0])}</span>')
            at = m.end()
        QLabel.setText(self, out + html.escape(shown[at:]))
        self.setToolTip(self._full if shown != self._full else "")


class ReShadeField(QWidget):
    """Off / Standard / Add-on, and the file name the game loads it under."""
    refreshed = pyqtSignal()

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
        self._name = self.load_as.currentData()     # the user's pick, see _show_name
        self.load_as.setFixedWidth(170)
        self.load_as.setToolTip(tips.RESHADE_LOAD_AS)
        self.hint = _HintLabel()
        self.hint.setObjectName("fieldHint")
        self.hint.hide()

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(7)
        row = QHBoxLayout()
        column.addLayout(row)
        column.addWidget(self.hint)
        row.setSpacing(12)
        for label, combo, stretch in (("ReShade", self.edition, 1), ("Load as", self.load_as, 0)):
            text = QLabel(label)
            text.setObjectName("fieldLabel")
            row.addWidget(text)
            row.addWidget(combo, stretch)

        self._soon = QTimer(self, singleShot=True, interval=0, timeout=self.refresh)
        self.edition.currentIndexChanged.connect(self._changed)
        self.load_as.currentIndexChanged.connect(self._name_picked)
        editor.installEventFilter(self)
        self.refresh()

    def eventFilter(self, obj, event):
        # Back from a file manager: files may have come or gone.
        if event.type() == QEvent.Type.WindowActivate and obj is self._editor:
            self._soon.start()
            obj._refresh_opti_dll_states()
        return super().eventFilter(obj, event)

    def value(self) -> str:
        return make_setting(self.edition.currentData(), self._name)

    def _name_picked(self, *_):
        self._name = self.load_as.currentData()
        self._changed()

    def _show_name(self):
        """OptiScaler loads ReShade under a fixed name, so the list is greyed
        out on Auto then (owner). The pick is kept for when it's off again."""
        self.load_as.blockSignals(True)
        self.load_as.setCurrentIndex(self.load_as.findData("auto" if self._via else self._name))
        self.load_as.blockSignals(False)
        # Greyed out too when the game has ReShade already: no name helps.
        self.load_as.setEnabled(bool(self.edition.currentData()) and not self._own and not self._via)

    def _changed(self, *_):
        self.refresh()
        if self._steam:
            self._editor._rebuild_steam_opts()

    def refresh(self, *_):
        """Say it here when a launch would leave ReShade out. With nothing
        wrong, say when OptiScaler loads it (WINEDLLOVERRIDES then has no name
        for it), and Add-on shows its ban risk (a line, never a popup: owner)."""
        self._own = self._via = False
        # What a launch adds to WINEDLLOVERRIDES, for the Launch tab's line.
        self.overrides = []
        problem = self._problem()
        self._show_name()
        if not problem and self.edition.currentData():
            last = unsupported_last(self._editor.game)
            if self._via:
                problem = tips.RESHADE_VIA_OPTI
            elif last:          # a note, not a block: it may have been switched since
                problem = tips.RESHADE_LAST_API.format(last)
            if self.edition.currentData() == "addon":
                problem = problem + tips.RESHADE_ADDON_SHORT if problem else tips.RESHADE_ADDON_RISK
        self.hint.setText(problem)
        self.hint.setVisible(bool(problem))
        self.refreshed.emit()

    def _problem(self) -> str:
        setting = self.value()
        if not setting:
            return ""
        if not get_reshade_version():
            return "Install ReShade in Settings → Tools first."
        editor = self._editor
        opti = editor._opti_setting_from_ui() if editor._opti_on() else ""
        route = optiscaler_route(opti)[0] if opti else ""
        proton_opti = proton_optiscaler_pick(opti) if route == "proton" else ""
        if self._steam:
            # Its exe is only known once Steam starts it. The names are known now.
            name = parse_setting(setting)[1]
            if name == "auto":
                name = auto_name(editor.game)
            if name and name == proton_opti:
                return f"ReShade won't load: Proton's OptiScaler uses {name}. Set OptiScaler to NAGO."
            self._via = route == "nago"
            self._adds("" if self._via else name)
            return ""
        exe = editor._current_exe_from_ui() or (editor.game.get("exe_path") or "").strip()
        if not exe:
            return ""
        game = dict(editor.game, exe_path=exe)
        # OptiScaler loads ReShade only when it gets in itself.
        with_opti = route == "nago" and not optiscaler_blocker(game, opti)
        if proton_opti and proton_supports_optiscaler(editor._opti_proton_build()) is False:
            proton_opti = ""        # that Proton ignores the setting
        plan = reshade_plan(game, setting, with_optiscaler=with_opti, proton_opti=proton_opti)
        if plan["own"]:
            self._own = True
            return f"This game already has {plan['own']}."
        blocker = plan["blocker"]
        if blocker:
            return f"ReShade won't load: {blocker}."
        self._via = plan["via"]
        self._adds("" if self._via else plan["dll"])
        return ""

    def _adds(self, dll: str):
        """Same names as reshade_deploy: OptiScaler loads ReShade without one."""
        self.overrides = ([dll[:-4]] if dll else []) + ["d3dcompiler_47"]

    def follow(self, *signals):
        """Look again once the change behind these signals is done."""
        for signal in signals:
            signal.connect(lambda *_: self._soon.start())
