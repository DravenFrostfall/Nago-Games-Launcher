"""Launch arguments, runtime overrides, environment fields and Wine DLL suggestions."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLineEdit, QPushButton, QWidget

from ..launch_options import parse_env_vars
from .. import tooltips as tips
from ..icons import ph_icon
from ..prefix import add_dll_overrides, builtin_overrides, find_proxy_dlls, parse_dll_overrides, remove_dll_overrides
from ..theme import _accent_text, _t
from ..widgets import _tight_btn
from ..widgets_base import _ElideLabel, NAGOCheckBox


def build_launch_fields(dialog):
    # Launch arguments — appended to the game's executable as argv
    dialog.launch_args_input = QLineEdit(dialog.game.get("launch_args", "") if dialog.game else "")
    dialog.launch_args_input.setObjectName("dlgInputMono")
    dialog.launch_args_input.setPlaceholderText("e.g. -windowed -novid -skipintro")
    dialog.launch_args_input.setToolTip(tips.LAUNCH_ARGS)
    dialog.launch_args_input.setParent(dialog._park)

    # NW.js override checkbox — both layouts show it beside the executable
    # it redirects. The user's launch args pass through to NW.js unchanged.
    # Add ticks it from the detection prompt; this is how you change your
    # mind later, or tick it on an entry added before the feature existed.
    dialog._use_nwjs_cb = NAGOCheckBox("Run through the NW.js runtime")
    dialog._use_nwjs_cb.setChecked(bool((dialog.game or {}).get("use_nwjs", 0)))
    dialog._use_nwjs_cb.setToolTip(
        tips.USE_NWJS)
    dialog._use_nwjs_cb.toggled.connect(lambda _c: dialog._refresh_nwjs_pill())
    # The Edit nav's Proton page tracks this box — see _sync_wine_toggle_state.
    # getattr because _sync_wine_toggle_state is assigned further down in
    # _build; the connection fires only on user interaction, long after
    # both exist.
    dialog._use_nwjs_cb.toggled.connect(
        lambda _c: (getattr(dialog, "_sync_wine_toggle_state", lambda: None)()))
    # MangoHud can't run inside NW.js — grey it out with the box.
    dialog._use_nwjs_cb.toggled.connect(lambda _c: dialog._sync_mangohud_state())
    dialog._use_nwjs_cb.setParent(dialog._park)

    # Environment variables — KEY=VALUE pairs, space-separated
    dialog.env_vars_input = EnvField(dialog.game.get("env_vars", "") if dialog.game else "")
    dialog.env_vars_input.setObjectName("dlgInputMono")
    dialog.env_vars_input.setPlaceholderText("e.g. PROTON_USE_OPTISCALER=1 DXVK_HUD=fps MANGOHUD=1")
    dialog.env_vars_input.setToolTip(tips.ENV_VARS)
    dialog.env_vars_input.setParent(dialog._park)

    # Launch hooks — pre/post commands
    dialog.pre_launch_input = QLineEdit(dialog.game.get("pre_launch_cmd", "") if dialog.game else "")
    dialog.pre_launch_input.setObjectName("dlgInputMono")
    dialog.pre_launch_input.setPlaceholderText("Pre-launch command")
    dialog.pre_launch_input.setToolTip(tips.PRE_LAUNCH)
    dialog.pre_launch_input.setParent(dialog._park)

    dialog.post_exit_input = QLineEdit(dialog.game.get("post_exit_cmd", "") if dialog.game else "")
    dialog.post_exit_input.setObjectName("dlgInputMono")
    dialog.post_exit_input.setPlaceholderText("Post-exit command")
    dialog.post_exit_input.setToolTip(tips.POST_EXIT)
    dialog.post_exit_input.setParent(dialog._park)

    # Store page — direct URL to the game's store/product page (GOG,
    # itch.io, Ren'Py page, …). Not offered for Steam: that URL is a pure
    # function of the appid and is computed in GameCard's context menu.
    dialog.store_url_input = QLineEdit(dialog.game.get("store_url", "") if dialog.game else "")
    dialog.store_url_input.setObjectName("dlgInputMono")
    dialog.store_url_input.setPlaceholderText("e.g. https://store.steampowered.com/app/1091500")
    dialog.store_url_input.setToolTip(tips.STORE_URL)
    dialog.store_url_input.setParent(dialog._park)


class EnvField(QLineEdit):
    """An Environment variables field that also shows the names NAGO puts in
    WINEDLLOVERRIDES for OptiScaler and ReShade, kept up to date as those
    change. Save and run own_text(), never text(): NAGO's names aren't stored
    (Play adds them from the live settings), so nothing is left behind."""

    def __init__(self, text=""):
        super().__init__(text)
        self._own, self._shown, self._added, self._names = "", None, [], []

    def own_text(self) -> str:
        """What the user typed. Exactly as it was, unless they edited it since."""
        text = self.text()
        return self._own if text == self._shown else remove_dll_overrides(text, self._added)

    def setText(self, text):
        """Set the user's own text. NAGO's names come back with show_dlls."""
        self._shown, self._added = None, []
        super().setText(text)

    def show_dlls(self, names=None) -> None:
        """Put these names in, in place of the last ones. Names the user lists
        themselves stay as they are."""
        if names is not None:
            self._names = list(dict.fromkeys(names))
        own = self.own_text()
        covered, _ = parse_dll_overrides(parse_env_vars(own).get("WINEDLLOVERRIDES", ""))
        added = [n for n in self._names if n not in covered]
        shown = add_dll_overrides(own, added) if added else own
        self._own, self._added, self._shown = own, added, shown
        if shown != self.text():
            at = self.cursorPosition()
            super().setText(shown)
            self.setCursorPosition(min(at, len(shown)))


def dll_hint(env_input: EnvField, folders, opti=lambda: "",
             adds=lambda: ([], [])) -> QWidget:
    """One line under an Environment variables field, for Wine entries:
    mod-loader DLLs in the game folder that WINEDLLOVERRIDES doesn't list
    yet (+ Add overrides, which writes them into the field as n,b), or a
    WINEDLLOVERRIDES group Wine would ignore. Hidden otherwise. `folders`
    is called again whenever the exe changes.

    `opti` returns OptiScaler's injection name (no ".dll") while it's on,
    else "". That name is never offered: NAGO puts OptiScaler in the game
    folder under it at launch, and won't replace a game's own file of
    that name — the line says so instead.

    `adds` returns the names a launch adds itself, (OptiScaler's, ReShade's).
    The field shows them (EnvField)."""
    row = QWidget()
    row.setMinimumHeight(26)    # same as the label it replaces, with or without the button
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(12)
    # Sits in the field's label row and takes the place of the
    # "Environment variables" label while it shows: one line, ending in …
    # with the full text on hover if it's still too long.
    lbl = _ElideLabel("", tooltip=False)    # its own colour-coded tip, set in _sync
    lbl.setObjectName("fieldHintSm")
    lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    h.addWidget(lbl, 1)
    btn = QPushButton("Add overrides")
    btn.setObjectName("secondary")
    # Link style: bold accent text and +, no fill or border; brighter and
    # underlined on hover, hand cursor.
    _app = QApplication.instance()
    _acc = (_app.property("nagoAccent") if _app else None) or "#4f46e5"
    _acc2 = (_app.property("nagoAccent2") if _app else None) or "#818cf8"
    _acc = _accent_text(_acc)
    _fg = _t(_acc2, _acc)
    _fg_hi = _t("#c7d2fe" if _acc2 == "#818cf8" else _acc2, _acc)
    btn.setStyleSheet(
        f"QPushButton#secondary {{ background: transparent; border: none; color: {_fg};"
        f" font-weight: 700; font-size: 14px; padding: 0 2px; }}"
        f"QPushButton#secondary:hover {{ background: transparent; border: none;"
        f" color: {_fg_hi}; text-decoration: underline; }}")
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setIcon(ph_icon("plus", 14, (_acc2, _acc)))
    _tight_btn(btn, 26)
    btn.setToolTip(tips.ADD_OVERRIDES)
    h.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
    st = {"found": find_proxy_dlls(folders()), "missing": []}
    _warn = _t("#fbbf24", "#b45309")
    _hint = _t("#e4e4e7", "#27272a")

    def _sync(*_a):
        val = parse_env_vars(env_input.text()).get("WINEDLLOVERRIDES", "")
        covered, problems = parse_dll_overrides(val)
        # opti() gives the name, or (name, blocked): with a plan from the
        # launch planner only a real blocker is a clash — the game's own
        # ASI loader under that name is used, not skipped.
        _o = opti() or ""
        _op, _blocked = (_o if isinstance(_o, tuple) else (_o, True))
        _op = (_op or "").lower()
        clash = _op if (_blocked and _op in st["found"]) else ""
        st["missing"] = [d for d in st["found"] if d not in covered and d != _op]
        _names = adds()
        _stopped = next(((n, who) for names, who in zip(_names, ("OptiScaler", "ReShade"))
                         for n in builtin_overrides(val, names) if n != "d3dcompiler_47"), None)
        _has = ("Custom DLLs: " + ", ".join(st["missing"])
                if st["missing"] else "")
        if problems:
            lbl.setStyleSheet(f"color: {_warn};")
            lbl.setText(f"Wine ignores “{problems[0]}”. Use n, b, n,b, b,n or nothing")
            lbl.setToolTip(tips.dll_hint_bad(problems[0]))
        elif clash:
            lbl.setStyleSheet(f"color: {_warn};")
            text = f"OptiScaler is skipped: the game has its own {clash}.dll"
            lbl.setText(text)
            # The line has no room for the rest.
            lbl.setToolTip(text + (". Pick another name in Display." if isinstance(_o, tuple) else ".")
                           + ("\n\nAlso in the game folder: "
                              + ", ".join(f"{d}.dll" for d in st["missing"]) if st["missing"] else ""))
        elif _stopped:
            lbl.setStyleSheet(f"color: {_warn};")
            lbl.setText(f"{_stopped[1]} won't load: remove {_stopped[0]} from WINEDLLOVERRIDES")
            lbl.setToolTip(tips.DLL_HINT_STOPPED)
        elif _has:
            lbl.setStyleSheet(f"color: {_hint};")
            lbl.setText(_has)
            lbl.setToolTip(tips.dll_hint_found(st["missing"]))
        show = bool(problems or clash or _stopped or st["missing"])
        row.setVisible(show)
        btn.setVisible(bool(st["missing"]))
        fl = getattr(row, "_field_label", None)
        if fl is not None:
            fl.setVisible(not show)     # the hint replaces "Environment variables"

    def _add():
        if st["missing"]:
            env_input.setText(add_dll_overrides(env_input.own_text(), st["missing"]))
            _update()

    def _update(*_a):
        env_input.show_dlls([n for names in adds() for n in names])
        _sync()

    def _rescan(*_a):
        st["found"] = find_proxy_dlls(folders())
        _update()

    btn.clicked.connect(_add)
    env_input.textChanged.connect(lambda _t: _sync())
    env_input.editingFinished.connect(_update)      # not while typing
    row._fill = True        # _v2_field: give it the label row's free width
    row._rescan = _rescan
    row._sync = _update
    _update()
    return row
