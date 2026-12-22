"""Context-menu styling and helpers, and the edit-menu filter for text fields."""

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QLineEdit, QMenu, QPlainTextEdit, QTextEdit,
    QWidget,
)

from .logs import _NAGOLog
from .theme import _t, DARK_TOKENS, LIGHT_TOKENS
from .icons import ph_label


def _menu_stylesheet() -> str:
    """Return the QMenu stylesheet for the current theme."""
    bg  = _t("#2a2a30", "#ffffff")
    bdr = _t("#424248", "#c8c8d0")
    sep = _t("#3a3a42", "#cfcfd7")
    return (
        f"QMenu {{ background: {bg}; border: 1px solid {bdr}; border-radius: 8px; padding: 4px; }}"
        f"QMenu::item {{ height: 0px; padding: 0px; }}"
        f"QMenu::separator {{ background: {sep}; height: 1px; margin: 4px 10px; }}"
    )


def _make_menu_row(menu: "QMenu", icon_name: str, label: str, disabled: bool = False,
                   hover_sync: bool = True, detail: str = ""):
    """Build a QWidgetAction with a Phosphor icon + text row for custom context menus.
    Returns (QWidgetAction, row_widget). Bypasses Qt/KDE icon column sizing.
    Pass disabled=True to render the row dimmed and non-interactive.
    detail: a short muted note at the right edge (e.g. a size).
    Pass hover_sync=False for rows INSIDE submenus — they must not call
    setActiveAction (two menu levels poking active-action state fight each
    other and Qt's sloppy timers, causing stuck/undrawn hover highlights);
    their QSS :hover styling is sufficient since submenus never nest."""
    from PyQt6.QtWidgets import QWidgetAction
    row = QWidget()
    row.setObjectName("menuRow")
    _hover_bg  = _t("#3d3d42", "#f0f0f4")
    DISABLED   = (DARK_TOKENS["__T_TEXT_DISABLED__"], LIGHT_TOKENS["__T_TEXT_DISABLED__"])
    _text_col  = _t("#f4f4f5", "#18181b")  if not disabled else _t(*DISABLED)
    _icon_col  = ("#a1a1aa", "#71717a")  if not disabled else DISABLED
    row.setStyleSheet(f"""
        QWidget#menuRow {{
            background: transparent; border-radius: 4px;
            padding: 0px;
        }}
        QWidget#menuRow:hover {{ background: {'transparent' if disabled else _hover_bg}; }}
    """)
    if disabled:
        row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    hl = QHBoxLayout(row)
    hl.setContentsMargins(10, 7, 18, 7)
    hl.setSpacing(10)
    ico = ph_label(icon_name, 16, _icon_col)
    ico.setFixedSize(20, 20)
    txt = QLabel(label)
    if not disabled:
        txt.setObjectName("menuRowText")
    else:
        txt.setStyleSheet(f"color: {_text_col}; background: transparent;")
    txt.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    hl.addWidget(ico)
    hl.addWidget(txt)
    hl.addStretch()
    if detail:
        hl.addSpacing(18)
        det = QLabel(detail)
        det.setStyleSheet(f"color: {_t('#8b8b94', '#71717a') if not disabled else _t(*DISABLED)};"
                          " background: transparent; font-size: 13px;")
        det.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(det)
    wa = QWidgetAction(menu)
    wa.setDefaultWidget(row)
    # Sync QMenu's internal current-action with the row under the cursor.
    # Widget rows swallow the mouse-moves QMenu's own hover tracking needs,
    # so without this (a) submenus attached via wa.setMenu() never open on
    # hover, and (b) an open submenu wouldn't close when hovering a sibling
    # row. setActiveAction on a plain action is a harmless no-op visually
    # (native item highlight is collapsed to 0px by _menu_stylesheet).
    if not disabled and hover_sync:
        def _row_enter(e, m=menu, a=wa):
            m.setActiveAction(a)
            # Sync submenu-title highlights against the entered action (see
            # _make_submenu_row — title highlight is explicit, not :hover,
            # because the submenu popup steals the grab and kills :hover the
            # instant it opens).
            for _sync in getattr(m, "_nago_sub_syncers", []):
                _sync(a)
        row.enterEvent = _row_enter
    return wa, row


def _make_submenu_row(menu: "QMenu", icon_name: str, label: str, submenu: "QMenu"):
    """Build a _make_menu_row-styled row that opens `submenu` on hover/click.
    The native QMenu::addMenu() title item is unusable here — _menu_stylesheet
    collapses native items to 0px height — so the title is a widget row with
    a caret-right glyph and the submenu attached via QAction.setMenu().

    Highlight is EXPLICIT, not QSS :hover: the submenu popup grabs the mouse
    the moment it opens, sending this row a Leave that kills :hover after one
    frame. Instead the row lights on enter, stays lit while its submenu is
    open (native menu behavior), and clears when another parent row is
    entered (via menu._nago_sub_syncers) or the menu hides.
    Returns (QWidgetAction, row_widget)."""
    wa, row = _make_menu_row(menu, icon_name, label)
    # Caret at the right edge, after the stretch added by _make_menu_row.
    _caret = ph_label("caret-right", 12, ("#a1a1aa", "#71717a"))
    _caret.setFixedSize(14, 14)
    _caret.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    row.layout().addWidget(_caret)
    wa.setMenu(submenu)

    _hover_bg = _t("#3d3d42", "#f0f0f4")
    _base_ss  = row.styleSheet()

    def _set_hl(on: bool):
        if on:
            row.setStyleSheet(
                f"QWidget#menuRow {{ background: {_hover_bg};"
                f" border-radius: 4px; padding: 0px; }}"
            )
        else:
            row.setStyleSheet(_base_ss)

    # Registered syncers run with the currently-hovered action (from row
    # enter hooks AND the menu-level _MenuHoverSync filter): light this row
    # iff it is the active one. Idempotent — safe to fire from both paths.
    _syncers = getattr(menu, "_nago_sub_syncers", [])
    _syncers.append(lambda a, w=wa: _set_hl(a is w))
    menu._nago_sub_syncers = _syncers
    menu.aboutToHide.connect(lambda: _set_hl(False))
    return wa, row


class _MenuHoverSync(QObject):
    """Menu-level hover corrector for menus with widget-action rows.

    While a submenu popup is open it owns the mouse grab, and enter/leave
    delivery to the parent menu's child row widgets becomes unreliable —
    fast pointer travel from one submenu title to another never fires the
    second row's enterEvent, so the first stays lit and active. The parent
    QMenu itself DOES still receive mouse moves in that state (Qt's popup
    forwarding — the same channel native sloppy switching uses), so this
    filter maps MouseMove → actionAt(pos) and drives the same idempotent
    sync the row hooks use."""

    def __init__(self, menu: "QMenu"):
        super().__init__(menu)
        self._menu = menu
        menu.installEventFilter(self)

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.MouseMove:
            act = self._menu.actionAt(ev.position().toPoint())
            if act is not None and act is not self._menu.activeAction():
                self._menu.setActiveAction(act)
                for _sync in getattr(self._menu, "_nago_sub_syncers", []):
                    _sync(act)
        return False


class NAGOEditMenuFilter(QObject):
    """App-wide replacement for Qt's built-in text-edit context menu.

    NAGO styles menus at each construction site — _menu_stylesheet() for the
    frame, _make_menu_row() to swap native items for Phosphor icon rows. Text
    widgets build their menu through QLineEdit/QTextEdit's own
    createStandardContextMenu(), which goes through neither, so right-clicking
    any input showed the desktop's native menu next to NAGO's custom ones.

    Hooked on QApplication rather than per widget: there are ~28 inputs
    constructed directly and no shared input base class to subclass, so a
    per-widget fix means touching all of them and remembering forever. This
    also picks up inputs added later, and the line edits Qt builds inside
    editable combo boxes and spin boxes, for free.

    Scope is deliberately narrow — an app-wide filter sees every context-menu
    event in the application, so anything that is not a Default-policy editable
    text widget returns False immediately and reaches its own handler
    untouched (GameCard.contextMenuEvent, the playtime popup, and so on).
    """

    _EDIT_TYPES = (QLineEdit, QTextEdit, QPlainTextEdit)

    def eventFilter(self, obj, ev):
        if ev.type() != QEvent.Type.ContextMenu:
            return False
        target = obj
        if not isinstance(target, self._EDIT_TYPES):
            # QAbstractScrollArea delivers context-menu events to its VIEWPORT,
            # not to the editor, so a QTextEdit/QPlainTextEdit is never itself
            # the receiver and an isinstance check on obj alone silently misses
            # every multi-line field. QLineEdit has no viewport and always
            # arrives directly — which is why the single-line inputs got NAGO's
            # menu from the start while the Steam result box kept the desktop's.
            _par = obj.parent() if isinstance(obj, QWidget) else None
            if (isinstance(_par, self._EDIT_TYPES)
                    and _par.viewport() is obj):
                target = _par
            else:
                return False
        # Respect the widget's own policy. An application filter runs BEFORE
        # QWidget.event() checks contextMenuPolicy, so without this a widget
        # set to CustomContextMenu would never emit customContextMenuRequested
        # and one set to NoContextMenu would sprout a menu it asked not to have.
        if target.contextMenuPolicy() != Qt.ContextMenuPolicy.DefaultContextMenu:
            return False
        try:
            self._popup(target, ev.globalPos())
        except Exception as e:
            # Fall through to Qt's native menu rather than leaving the user
            # with no menu at all.
            _NAGOLog.session(f"[warn] NAGOEditMenuFilter: {e}")
            return False
        return True

    @staticmethod
    def _state(w) -> dict:
        """Normalise QLineEdit and Q(Plain)TextEdit into one set of flags."""
        if isinstance(w, QLineEdit):
            # Qt refuses cut/copy on a masked field, and replicating that is
            # NOT cosmetic: NAGO's GOG code input is EchoMode.Password, so a
            # menu that only checked hasSelectedText() would happily put a
            # live GOG authorization code on the clipboard.
            _visible = w.echoMode() == QLineEdit.EchoMode.Normal
            return {
                "undo":     w.isUndoAvailable(),
                "redo":     w.isRedoAvailable(),
                "sel":      w.hasSelectedText(),
                "copy":     w.hasSelectedText() and _visible,
                "ro":       w.isReadOnly(),
                "any_text": bool(w.text()),
            }
        doc = w.document()
        cur = w.textCursor()
        return {
            "undo":     doc.isUndoAvailable(),
            "redo":     doc.isRedoAvailable(),
            "sel":      cur.hasSelection(),
            "copy":     cur.hasSelection(),
            "ro":       w.isReadOnly(),
            "any_text": bool(w.toPlainText()),
        }

    def _popup(self, w, global_pos):
        st = self._state(w)
        cb = QApplication.clipboard()
        try:
            has_clip = bool(cb is not None and cb.text())
        except RuntimeError:
            has_clip = False

        menu = QMenu(w)
        menu.setWindowFlags(menu.windowFlags()
                            | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        _MenuHoverSync(menu)

        # (glyph, label, enabled, slot). None = separator. Order and grouping
        # match the platform menu this replaces, so muscle memory still works.
        spec = [
            ("arrows-counter-clockwise", "Undo",       st["undo"] and not st["ro"], w.undo),
            ("arrows-clockwise",         "Redo",       st["redo"] and not st["ro"], w.redo),
            None,
            ("scissors",                 "Cut",        st["copy"] and not st["ro"], w.cut),
            ("copy",                     "Copy",       st["copy"],                  w.copy),
            ("clipboard-text",           "Paste",      has_clip and not st["ro"],   w.paste),
            ("eraser",                   "Delete",     st["sel"] and not st["ro"],
             (w.del_ if isinstance(w, QLineEdit)
              else (lambda _w=w: _w.textCursor().removeSelectedText()))),
            None,
            ("selection-all",            "Select All", st["any_text"],              w.selectAll),
        ]

        handlers = {}
        for item in spec:
            if item is None:
                menu.addSeparator()
                continue
            glyph, label, enabled, slot = item
            act, _row = _make_menu_row(menu, glyph, label, disabled=not enabled)
            menu.addAction(act)
            if enabled:
                handlers[act] = slot

        chosen = menu.exec(global_pos)
        slot = handlers.get(chosen)
        # The menu is parented to the input widget, so C++ keeps it alive after
        # this function's Python reference goes out of scope: every right-click
        # would otherwise leave another QMenu (plus its nine row widgets and a
        # _MenuHoverSync) attached to the field for the life of the window.
        # Beyond the leak, the orphaned wrappers reliably SEGV PyQt/SIP at
        # interpreter shutdown — reproduced 5/5, and 5/5 clean with this
        # cleanup. Resolve the action first: `chosen` is owned by the menu, and
        # the slot may spin its own event loop, which is when the deferred
        # delete would actually run.
        handlers.clear()
        menu.deleteLater()
        if slot is not None:
            slot()
