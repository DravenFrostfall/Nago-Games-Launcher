"""Editable path dropdowns for the game's program and its install folder."""
import html
import os
from pathlib import Path

from PyQt6.QtCore import Qt, QRect, pyqtSignal
from PyQt6.QtGui import QIcon, QPainter
from PyQt6.QtWidgets import QLineEdit, QSizePolicy

from ..combos import NAGOComboBox
from ..icons import ph_icon
from ..install_detect import _rank_exe_candidates
from ..saves import _find_install_dir
from ..threads import _NAGOThread

_BROWSE = "\x00browse"
_NATIVE_EXTS = (".sh", ".x86_64", ".x86", ".appimage")


def _is_native_program(path: str, name: str) -> bool:
    if name.lower().endswith(_NATIVE_EXTS):
        return True
    if "." in name or not os.access(path, os.X_OK):
        return False
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def scan_root(folder: str) -> str:
    """The folder to list programs from, or "" when it's too broad to walk:
    a home folder or a whole drive isn't one game."""
    if not folder or not os.path.isabs(folder) or not os.path.isdir(folder):
        return ""
    root = os.path.realpath(folder)
    home = os.path.realpath(Path.home())
    if os.path.ismount(root) or os.path.commonpath([root, home]) == root:
        return ""
    return os.path.normpath(folder)


def find_programs(root: str, native: bool, stop=lambda: False) -> list:
    """Programs under `root`, likeliest first, without uninstallers, redists
    and crash reporters."""
    found = []
    for base, dirs, files in os.walk(root):
        if stop():
            return []
        # A Wine prefix kept inside the game folder is full of Wine's own programs.
        dirs[:] = [d for d in dirs if d not in ("drive_c", "dosdevices")]
        for name in files:
            path = os.path.join(base, name)
            if _is_native_program(path, name) if native else name.lower().endswith(".exe"):
                found.append(path)
    # Sorted first: equal ranks would otherwise come in whatever order the disk has.
    return _rank_exe_candidates(sorted(found), root)[0]


class _ProgramScan(_NAGOThread):
    found = pyqtSignal(str, list)

    def __init__(self, root, native):
        super().__init__()
        self._root, self._native = root, native

    def run(self):
        self.found.emit(self._root, find_programs(self._root, self._native,
                                                  self.isInterruptionRequested))


class _PathLine(QLineEdit):
    """text() is always the real path. The short label is only painted, and
    only while the field isn't being edited, so everything that reads or
    listens to this field keeps getting the full path."""
    def __init__(self, box):
        super().__init__(box)
        self._box = box
        self.setStyleSheet("background: transparent; border: none; padding: 0;")
        self.textChanged.connect(self._sync_tip)

    def _sync_tip(self):
        tip = html.escape(self.text())
        self.setToolTip(tip)
        self._box.setToolTip(tip)

    def paintEvent(self, event):
        if self.hasFocus() or not self.text():
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        # 2 px: QLineEdit's own text inset, so the text doesn't shift on focus.
        room = QRect(self.rect()).adjusted(2, 0, -2, 0)
        painter.drawText(room, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         self.fontMetrics().elidedText(
                             self._box.label(self.text()), Qt.TextElideMode.ElideMiddle,
                             room.width()))
        painter.end()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._box.set_editing(True)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._box.set_editing(False)


class _PathBox(NAGOComboBox):
    def __init__(self, text, placeholder, browse):
        super().__init__()
        self._browse = browse
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        # The line inside takes the keyboard. One Tab stop, not two.
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.line = _PathLine(self)
        self.line.setPlaceholderText(placeholder)
        self.line.setText(text)

    def label(self, path):
        return path

    def set_editing(self, on):
        self.setProperty("editing", on)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.line.setGeometry(11, 2, max(0, self.width() - 46), self.height() - 4)

    def initStyleOption(self, option):
        super().initStyleOption(option)
        option.currentText = ""
        option.currentIcon = QIcon()

    def _fill(self, paths, action, note=""):
        self.clear()
        # 72: a list row's side margins, the check and the popup's own inset.
        # The popup grows to its longest row, so a long path would leave the window.
        metrics = self.line.fontMetrics()
        for path in paths:
            self.addItem(metrics.elidedText(self.label(path), Qt.TextElideMode.ElideMiddle,
                                            self.width() - 72), path)
        if note:
            self.addItem(note, "")
            self.model().item(self.count() - 1).setEnabled(False)
        if self.count():
            self.insertSeparator(self.count())
        self.addItem(ph_icon("folder-open"), action, _BROWSE)
        current = os.path.normpath(self.line.text().strip() or "/")
        self.setCurrentIndex(next((i for i, p in enumerate(paths)
                                   if os.path.normpath(p) == current), -1))

    def showPopup(self):
        self._populate()
        super().showPopup()
        for i, row in enumerate(self._popup._rows):
            path = self.itemData(i)
            if row is not None and path and path != _BROWSE:
                row.setToolTip(html.escape(path))

    def wheelEvent(self, event):
        event.ignore()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_F4):
            self.showPopup()
        else:
            event.ignore()

    def _on_item_selected(self, row):
        choice = self.itemData(row)
        if choice == _BROWSE:
            self.hidePopup()
            self._browse()
        elif choice and choice != self.line.text():
            self._pick(choice)

    def _pick(self, path):
        self.line.setText(path)


class ProgramBox(_PathBox):
    """The program NAGO starts, picked from those in the install folder."""
    def __init__(self, text, placeholder, browse, *, folder, native=False, picked=None):
        self._folder = folder           # () -> the install folder as shown
        super().__init__(text, placeholder, browse)
        self._native = native
        self._picked = picked
        self._scan = None
        self._root = None               # the folder _programs belongs to
        self._programs = []

    def label(self, path):
        root = self._folder()
        try:
            return str(Path(path).relative_to(root)) if root else path
        except ValueError:
            return path

    def _refresh(self):
        """Scan in the background when the folder isn't the one we know."""
        root = scan_root(self._folder() or _find_install_dir(self.line.text().strip()))
        if root == self._root:
            return
        self._stop_scan()
        self._root, self._programs = root, []
        if root:
            self._scan = _ProgramScan(root, self._native)
            self._scan.found.connect(self._found)
            self._scan.start()

    def _stop_scan(self):
        if self._scan is not None:
            self._scan.requestInterruption()
            self._scan = None

    def _found(self, root, programs):
        if root != self._root:
            return                      # the folder changed meanwhile
        self._scan, self._programs = None, programs
        popup = self._live_popup()
        if popup is not None and popup.isVisible():
            self.hidePopup()
            self.showPopup()            # opened mid-scan: show the full list

    def _populate(self):
        self._refresh()
        paths = [p for p in self._programs if os.path.isfile(p)]
        current = self.line.text().strip()
        if os.path.isfile(current) and os.path.normpath(current) not in paths:
            paths.insert(0, current)
        self._fill(paths, "Browse for another file…",
                   "Looking for programs…" if self._scan is not None else "")

    def _pick(self, path):
        super()._pick(path)
        if self._picked:
            self._picked()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()                 # usually done before the list is opened

    def hideEvent(self, event):
        super().hideEvent(event)
        if self._scan is not None:
            self._stop_scan()
            self._root = None           # unfinished: start over next time


class InstallFolderBox(_PathBox):
    """The install folder, or a folder between it and the program."""
    def __init__(self, text, placeholder, browse, *, program):
        self._program = program         # () -> the program's path
        super().__init__(text, placeholder, browse)

    def _populate(self):
        """Only folders of this game. Never offer one above the install folder:
        that would be the whole library."""
        exe = self._program()
        current = self.line.text().strip()
        paths = []
        if exe and os.path.isfile(exe):
            inside = Path(os.path.normpath(exe)).parents
            tops = [Path(os.path.normpath(p)) for p in (current, _find_install_dir(exe)) if p]
            top = min((t for t in tops if t in inside), key=lambda t: len(t.parts), default=None)
            if top is not None:
                paths = [str(p) for p in inside if p == top or top in p.parents][::-1]
        if os.path.isdir(current) and os.path.normpath(current) not in paths:
            paths.insert(0, current)
        self._fill(paths, "Choose another folder…")
