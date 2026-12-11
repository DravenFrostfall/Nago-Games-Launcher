"""Save backups tab pieces built on backup_engine: a worker that runs one
engine call off the UI thread, the match box with its ?/✓ button, and the
"Which game is this?" picker."""

from PyQt6.QtCore import pyqtSignal, QSize, Qt, QTimer
from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout,
)

from . import backup_engine as engine
from . import tooltips as tips
from .combos import NAGOComboBox
from .icons import ph_icon
from .logs import _NAGOLog
from .theme import _t
from .threads import _NAGOThread
from .widgets_base import _NAGODialog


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
    job.start()
    return job


class MatchBox(NAGOComboBox):
    """Looks exactly like a dropdown; clicking it opens the match picker
    instead of a list (`pick_requested`)."""
    pick_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(34)
        self.setMinimumWidth(0)
        self.setMinimumContentsLength(0)
        self.addItem("")

    def set_text(self, text: str, tip: str = ""):
        self.setItemText(0, text)
        self.setToolTip(tip or text)

    def showPopup(self):
        self.pick_requested.emit()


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


class MatchPickerDialog(_NAGODialog):
    """Which game is this? Suggestions with how many save files each finds,
    a search box, and a way out to the game's own folders.

    After exec(): `chosen` is the picked title; `use_own_folders` is True if
    the user chose that instead."""

    def __init__(self, game: dict, suggestions: list, current: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Which game is this?")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumSize(560 + self._SHADOW * 2, 420 + self._SHADOW * 2)
        self._game = game
        self._job = None
        self.chosen = ""
        self.use_own_folders = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)

        t = QLabel("Which game is this?")
        t.setObjectName("dlgTitle")
        lay.addWidget(t)
        sub = QLabel(f"Pick the Ludusavi entry for <b>{_esc(game.get('name', ''))}</b>. "
                     "The number shows how many save files each one finds right now.")
        sub.setWordWrap(True)
        sub.setObjectName("fieldHintSm")
        lay.addWidget(sub)

        self._search = QLineEdit()
        self._search.setObjectName("dlgInput")
        self._search.setPlaceholderText("Search Ludusavi's game list")
        self._search.setClearButtonEnabled(True)
        self._search.returnPressed.connect(self._run_search)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(500)
        self._debounce.timeout.connect(self._run_search)
        self._search.textEdited.connect(lambda _t: self._debounce.start())
        lay.addWidget(self._search)

        self._list = QListWidget()
        self._list.setObjectName("saveList")
        self._list.itemDoubleClicked.connect(lambda _i: self._accept_pick())
        self._list.currentItemChanged.connect(lambda *_: self._sync())
        lay.addWidget(self._list, 1)

        self._status = QLabel("")
        self._status.setObjectName("fieldHint")
        lay.addWidget(self._status)

        row = QHBoxLayout()
        row.setSpacing(8)
        own = QPushButton("  Use my own folders")
        own.setIcon(ph_icon("folder-simple", 18))
        own.setIconSize(QSize(18, 18))
        own.setObjectName("secondary")
        own.setToolTip("None of these: back up folders you pick yourself (switches to Custom paths).")
        own.clicked.connect(self._pick_own)
        row.addWidget(own)
        row.addStretch(1)
        cancel = QPushButton("  Cancel")
        cancel.setIcon(ph_icon("x", 18))
        cancel.setIconSize(QSize(18, 18))
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self._ok = QPushButton("  Use this game")
        self._ok.setIcon(ph_icon("check", 18))
        self._ok.setIconSize(QSize(18, 18))
        self._ok.setObjectName("primary")
        self._ok.clicked.connect(self._accept_pick)
        row.addWidget(self._ok)
        lay.addLayout(row)

        self._fill(suggestions, current)
        if not suggestions:
            self._status.setText("No suggestions. Search for the game above.")
        self.resize(560 + self._SHADOW * 2, 460 + self._SHADOW * 2)
        self._search.setFocus()

    def _fill(self, items: list, current: str = ""):
        self._list.clear()
        for title, n in items:
            it = QListWidgetItem(f"{title}    ·    {_files_text(n)}")
            it.setData(Qt.ItemDataRole.UserRole, title)
            if n <= 0:
                it.setForeground(Qt.GlobalColor.gray)
            self._list.addItem(it)
            if title == current:
                self._list.setCurrentItem(it)
        if self._list.currentItem() is None and self._list.count():
            self._list.setCurrentRow(0)
        self._sync()

    def _sync(self):
        self._ok.setEnabled(self._list.currentItem() is not None)

    def _run_search(self):
        q = self._search.text().strip()
        if len(q) < 2:
            return
        self._status.setText("Searching…")
        self._query = q
        self._job = run_job(engine.search, self._game, q,
                            on_done=lambda res, q=q: self._on_results(q, res),
                            on_failed=lambda m: self._status.setText(m))

    def _on_results(self, q: str, res: list):
        if q != self._search.text().strip():
            return                      # an older search; a newer one is coming
        self._fill(res)
        self._status.setText("" if res else f"Nothing found for “{q}”.")

    def _accept_pick(self):
        it = self._list.currentItem()
        if it is None:
            return
        self.chosen = it.data(Qt.ItemDataRole.UserRole)
        self.accept()

    def _pick_own(self):
        self.use_own_folders = True
        self.accept()

    def done(self, r):
        if self._job is not None:
            self._job.stop_safely() if hasattr(self._job, "stop_safely") else None
        super().done(r)


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
