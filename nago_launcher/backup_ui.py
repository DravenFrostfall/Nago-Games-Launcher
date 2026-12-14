"""Save backups tab pieces built on backup_engine: a worker that runs one
engine call off the UI thread, and the match dropdown (searchable) with its
?/✓ button."""

from PyQt6.QtCore import pyqtSignal, QEvent, QSize, Qt, QTimer
from PyQt6.QtWidgets import QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from . import backup_engine as engine
from . import tooltips as tips
from .combos import _NAGOComboPopup, NAGOComboBox
from .proton import _COMBO_DETAIL_ROLE
from .icons import ph_icon
from .logs import _NAGOLog
from .theme import _t
from .threads import _NAGOThread


class EngineJob(_NAGOThread):
    """Run one blocking engine call in the background. done(result) or
    failed(message) fires on the UI thread."""
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs = fn, args, kwargs

    def run(self):
        try:
            self.done.emit(self._fn(*self._args, **self._kwargs))
        except engine.EngineError as e:
            self.failed.emit(str(e))
        except Exception as e:      # never let a worker die silently
            _NAGOLog.session(f"[backup] {getattr(self._fn, '__name__', 'job')} crashed: {e!r}")
            self.failed.emit(f"Something went wrong: {e}")


_JOBS: set = set()


def run_job(fn, *args, on_done=None, on_failed=None, **kwargs) -> EngineJob:
    """Start an EngineJob, keeping it alive until it finishes."""
    job = EngineJob(fn, *args, **kwargs)
    _JOBS.add(job)
    if on_done:
        job.done.connect(on_done)
    if on_failed:
        job.failed.connect(on_failed)
    job.finished.connect(lambda j=job: _JOBS.discard(j))
    def failed(message):
        _JOBS.discard(job)
        job.failed.emit(message)

    job.start_or_fail(failed)
    return job


class _MatchPopup(_NAGOComboPopup):
    """The match dropdown's popup: Nago's usual list with a search field on
    top. Typing searches Ludusavi's game list and the rows become the
    results; Up/Down/Enter/Esc still drive the list from the field."""
    _SEARCH_MIN = 2

    def __init__(self, combo: "MatchBox"):
        super().__init__(combo)
        top = QWidget(self)
        top.setObjectName("transparentBg")
        tl = QVBoxLayout(top)
        tl.setContentsMargins(12, 12, 12, 2)
        tl.setSpacing(6)
        self._search = QLineEdit(top)
        self._search.setObjectName("dlgInput")
        self._search.setPlaceholderText("Search Ludusavi's game list")
        self._search.setClearButtonEnabled(True)
        self._search.setFixedHeight(34)
        self._search.installEventFilter(self)
        tl.addWidget(self._search)
        self._status = QLabel("", top)
        self._status.setObjectName("fieldHintSm")
        self._status.hide()
        tl.addWidget(self._status)
        self.layout().insertWidget(0, top)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(450)
        self._debounce.timeout.connect(self._run_search)
        self._search.textEdited.connect(self._on_text)
        self._job = None

    def showUnder(self, combo):
        super().showUnder(combo)
        # Room for the search field and readable results.
        if self.width() < 400 + self._SHADOW * 2:
            self.setFixedWidth(400 + self._SHADOW * 2)
        self._search.setFocus()
        self._fetch_related()

    def _fetch_related(self):
        """Games from the same series, looked up fresh (once per pick), so
        the list isn't just the current match after a search pick."""
        combo, game = self._combo, self._combo.game()
        cur = combo.current_title()
        if not game or combo.related_done(cur):
            return
        self._rel_job = run_job(engine.related, game, cur,
                                on_done=lambda res, c=cur: self._on_related(c, res),
                                on_failed=lambda _m: None)

    def _on_related(self, cur: str, res: list):
        try:
            changed = self._combo.add_related(cur, res)
            if changed and self.isVisible() and not self._combo.searching():
                self._rebuild()
        except RuntimeError:
            pass

    def _rebuild(self):
        while self._clyt.count():
            w = self._clyt.takeAt(0).widget()
            if w is not None:
                w.hide()                # gone now, not on the next tick
                w.deleteLater()
        self._rows = []
        self._build()
        # Show and lay the new rows out now: Qt only shows widgets added to
        # an open popup on the next tick, and hidden rows measure as nothing.
        for i in range(self._clyt.count()):
            w = self._clyt.itemAt(i).widget()
            if w is not None:
                w.show()
        self._clyt.invalidate()
        self._clyt.activate()
        self._content.adjustSize()
        pos = self.pos()
        w = self.width()
        super().showUnder(self._combo)      # re-fits rows and height
        self.setFixedWidth(max(w, self.width()))
        self.move(pos)
        self._search.setFocus()

    def _say(self, text: str):
        self._status.setText(text)
        self._status.setVisible(bool(text))

    def _on_text(self, text: str):
        if len(text.strip()) < self._SEARCH_MIN:
            self._debounce.stop()
            self._say("")
            if self._combo.searching():
                self._combo.restore_items()
                self._rebuild()
            return
        self._debounce.start()

    def _run_search(self):
        q = self._search.text().strip()
        game = self._combo.game()
        if len(q) < self._SEARCH_MIN or not game:
            return
        self._say("Searching…")
        self._job = run_job(engine.search, game, q,
                            on_done=lambda res, q=q: self._on_results(q, res),
                            on_failed=lambda m: self._say(m))

    def _on_results(self, q: str, res: list):
        try:
            if not self.isVisible() or q != self._search.text().strip():
                return                  # closed, or an older search
        except RuntimeError:
            return
        self._combo.show_results(res)
        self._say("" if res else f"Nothing found for “{q}”.")
        self._rebuild()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_search", None):
            if event.type() == QEvent.Type.KeyPress and event.key() in (
                    Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return,
                    Qt.Key.Key_Enter, Qt.Key.Key_Escape):
                self.keyPressEvent(event)
                return True
            return False
        return super().eventFilter(obj, event)

    def hideEvent(self, event):
        self._debounce.stop()
        super().hideEvent(event)
        try:
            self._combo.popup_closed()
        except RuntimeError:
            pass


class MatchBox(NAGOComboBox):
    """The Ludusavi match as a real dropdown: the best guesses with how many
    save files each found, a search field to find any other game, and "Use
    my own folders". Picking a game emits title_chosen."""
    title_chosen = pyqtSignal(str, int)     # title, save files (-1 = unknown)
    own_folders_requested = pyqtSignal()
    suggestions_changed = pyqtSignal(list)  # [(title, files)] after a series lookup
    closed = pyqtSignal()
    _OWN = "\x00own"
    _FILES_ROLE = Qt.ItemDataRole.UserRole + 7

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(34)
        self.setMinimumWidth(0)
        self.setMinimumContentsLength(0)
        self._base = ("", [], "", "")
        self._searching = False
        self._game_fn = lambda: None
        self._related_for = None            # the pick the series lookup ran for

    def minimumSizeHint(self):
        # Never ask for room by the length of the picked title: a long name
        # ("HoneySelect2Libido DX") used to push the box past its half of the
        # row, squeezing Ludusavi / Custom paths and breaking the line-up
        # with the tiles above. The text elides instead.
        h = super().minimumSizeHint()
        return QSize(80, h.height())

    def sizeHint(self):
        h = super().sizeHint()
        return QSize(80, h.height())

    def set_game(self, fn):
        """fn() -> the game dict searches run for."""
        self._game_fn = fn

    def game(self):
        return self._game_fn()

    def set_items(self, current: str, suggestions, placeholder: str = "", tip: str = ""):
        """The normal list. suggestions: [(title, save files or None)].
        current '' shows `placeholder` in the box."""
        self._base = (current, list(suggestions or []), placeholder, tip)
        self._searching = False
        items = [(t, n) for t, n in (suggestions or []) if t]
        if current and current not in [t for t, _n in items]:
            items.insert(0, (current, None))
        self._fill(items, current, placeholder)
        self.setToolTip(tip or current or placeholder)

    def current_title(self) -> str:
        return self._base[0]

    def related_done(self, cur: str) -> bool:
        return self._related_for == cur

    def add_related(self, cur: str, res) -> bool:
        """Merge a series lookup into the guesses. True if the list grew."""
        self._related_for = cur
        if cur != self._base[0]:
            return False                    # the match changed meanwhile
        cur_t, sugg, ph, tip = self._base
        have = {t for t, _n in sugg}
        new = [(t, n) for t, n in res if t and t not in have]
        if not new:
            return False
        sugg = list(sugg) + new
        # The match first, then games with saves, then the rest, as match() orders them.
        head = [x for x in sugg if x[0] == cur_t]
        rest = sorted((x for x in sugg if x[0] != cur_t), key=lambda x: (x[1] or 0) <= 0)
        sugg = (head + rest)[:10]
        self.suggestions_changed.emit(sugg)
        if not self._searching:
            self.set_items(cur_t, sugg, ph, tip)
        else:
            self._base = (cur_t, sugg, ph, tip)
        return True

    def restore_items(self):
        cur, sugg, ph, tip = self._base
        self.set_items(cur, sugg, ph, tip)

    def show_results(self, results):
        """Search results replace the list while the popup is open."""
        self._searching = True
        self._fill([(t, n) for t, n in results if t], self._base[0], self._base[2])

    def searching(self) -> bool:
        return self._searching

    def _fill(self, items, current, placeholder):
        self.blockSignals(True)
        self.clear()
        for t, n in items:
            self.addItem(t, t)
            self.setItemData(self.count() - 1, -1 if n is None else int(n), self._FILES_ROLE)
            if n is not None:
                self.setItemData(self.count() - 1, _files_text(n), _COMBO_DETAIL_ROLE)
        if items:
            self.insertSeparator(self.count())
        self.addItem("Use my own folders", self._OWN)
        self.setPlaceholderText(placeholder)
        self.setCurrentIndex(self.findData(current) if current else -1)
        self.blockSignals(False)

    def showPopup(self):
        old = self._live_popup()
        if old is not None:
            old.hide()
            old.deleteLater()
        self._popup = _MatchPopup(self)
        self._popup.item_selected.connect(self._on_item_selected)
        self._set_open(True)
        self._popup.showUnder(self)

    def popup_closed(self):
        if self._searching:
            self.restore_items()
        self.closed.emit()

    def _on_item_selected(self, row: int):
        d = self.itemData(row)
        if d is None:                       # separator
            return
        # After the popup has closed (it hides right after this returns), so
        # a dialog opened by the choice never sits under the dropdown.
        if d == self._OWN:
            QTimer.singleShot(0, self.own_folders_requested.emit)
        else:
            # The current item too: picking the guess is how you confirm it.
            n = self.itemData(row, self._FILES_ROLE)
            n = -1 if n is None else int(n)
            QTimer.singleShot(0, lambda t=d, n=n: self.title_chosen.emit(t, n))


class ConfirmButton(QPushButton):
    """The ? / ✓ beside the match box. Amber ? while the match is a guess
    (click to confirm), green ✓ once confirmed (clicking does nothing; change
    the match with the box)."""
    confirm_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("compatBtn")
        self.setFixedSize(34, 34)
        self.setIconSize(QSize(18, 18))
        self.setStyleSheet("padding: 0;")
        self._confirmed = False
        self.clicked.connect(self._on_click)
        self.set_confirmed(False)

    def set_confirmed(self, yes: bool):
        self._confirmed = bool(yes)
        if self._confirmed:
            self.setIcon(ph_icon("check", 18, _t("#4ade80", "#16a34a")))
            self.setToolTip(tips.BK_MATCH_CONFIRMED)
            self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            self.setIcon(ph_icon("question", 18, _t("#fbbf24", "#d97706")))
            self.setToolTip(tips.BK_MATCH_UNCONFIRMED)
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def is_confirmed(self) -> bool:
        return self._confirmed

    def _on_click(self):
        if not self._confirmed:
            self.confirm_requested.emit()


def _files_text(n: int) -> str:
    if n <= 0:
        return "no saves found"
    return f"{n} save file{'s' if n != 1 else ''}"
