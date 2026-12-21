"""One optional, independent Linux application shortcut per game."""
from contextlib import closing
import html
import sqlite3
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QToolButton

from .. import companions
from ..threads import _NAGOThread
from ..combos import NAGOComboBox
from ..db import db_con
from ..icons import ph_icon
from ..widgets_base import NAGOMessageBox


class _Import(_NAGOThread):
    completed = pyqtSignal(str, str)

    def __init__(self, source, path):
        super().__init__()
        self.source, self.path = source, path

    def run(self):
        try:
            path = companions.import_app(self.source, self.path)
        except Exception as exc:
            self.completed.emit("", str(exc))
        else:
            self.completed.emit(path, "")


class _CopyDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        QHBoxLayout(self).addWidget(QLabel("Importing companion app…"))
        self.path = self.error = ""

    def reject(self):
        pass  # Keep the editor modal until the copy has finished.

    def finish(self, path, error):
        self.path, self.error = path, error
        self.accept()


class CompanionField(NAGOComboBox):
    """The displayed name is editable. Only a deliberate selection changes the path."""
    def __init__(self, editor):
        super().__init__()
        self.original = editor.game.get("companion_path") or ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Companion app")
        # A separate editor avoids QComboBox completion changing the executable
        # while someone is typing a per-game shortcut name.
        self.name = QLineEdit(self)
        self.name.setMaxLength(48)
        self.name.setAccessibleName("Companion shortcut name")
        self.name.setStyleSheet("background: transparent; border: none; padding: 0;")
        self.remove = QToolButton(self)
        self.remove.setIcon(ph_icon("x", 14))
        self.remove.setAutoRaise(True)
        self.remove.setAccessibleName("Remove companion shortcut")
        self.remove.setToolTip("Remove shortcut only. Keep the application files.")
        self.remove.clicked.connect(lambda: self._select(""))
        self._select(self.original, editor.game.get("companion_name"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.name.setGeometry(12, 2, max(0, self.width() - 76), self.height() - 4)
        self.remove.setGeometry(self.width() - 60, (self.height() - 24) // 2, 24, 24)

    def initStyleOption(self, option):
        super().initStyleOption(option)
        option.currentText = ""
        option.currentIcon = QIcon()

    def _select(self, path, name="", folder=None):
        self.path, self.folder = path, folder
        self.name.setText((name or self._suggest(Path(path))) if path else "")
        self.name.setCursorPosition(0)
        self.name.setPlaceholderText("Shortcut name" if path else "Select companion app…")
        self.name.setReadOnly(not path)
        self.name.setFocusPolicy(Qt.FocusPolicy.StrongFocus if path else Qt.FocusPolicy.NoFocus)
        self.name.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not path)
        self.remove.setVisible(bool(path))
        tip = html.escape(path) + "<br>Edit the shortcut name here." if path else ""
        self.setToolTip(tip)
        self.name.setToolTip(tip)
        self.setCurrentIndex(self.findData(path) if path else -1)

    def _populate(self):
        self.clear()
        self.addItem(ph_icon("folder-open"), "Link existing application…", "link")
        self.addItem(ph_icon("folder-plus"), "Import application folder…", "import")
        with closing(db_con()) as con:
            apps = con.execute("SELECT path, name FROM companions ORDER BY name COLLATE NOCASE, path").fetchall()
        for path, name in apps:
            try:
                if not companions.managed(path) or not Path(path).is_file():
                    continue
            except (OSError, RuntimeError):
                continue
            if self.count() == 2:
                self.insertSeparator(2)
            self.addItem(name or self._suggest(Path(path)), path)
        self.setCurrentIndex(self.findData(self.path) if self.path else -1)

    def showPopup(self):
        try:
            self._populate()
        except sqlite3.Error as exc:
            NAGOMessageBox.warning(self, "Companion App", html.escape(str(exc)))
            return
        super().showPopup()
        for i, label in enumerate(self._popup._rows):
            if label is None:
                continue
            action = self.itemData(i)
            if action == "link":
                label.setToolTip("Run the app in its current folder. Recommended for mod managers.")
            elif action == "import":
                label.setToolTip("Copy the folder into NAGO. If this puts mods on a different filesystem "
                                 "from the game, the manager may have to copy files instead of using hardlinks.")
            elif action:
                label.setToolTip(html.escape(action))

    def wheelEvent(self, event):
        event.ignore()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Down, Qt.Key.Key_Up,
                            Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F4):
            self.showPopup()
        else:
            event.ignore()

    def _on_item_selected(self, row):
        choice = self.itemData(row)
        if choice in ("import", "link"):
            self.hidePopup()
            self._browse(choice == "import")
        elif choice and choice != self.path:
            self._select(choice, self.itemText(row))

    def _browse(self, importing):
        try:
            self._pick(importing)
        except (ValueError, RuntimeError, OSError) as exc:
            NAGOMessageBox.warning(self, "Companion App", html.escape(str(exc)))

    def _pick(self, importing):
        start = Path(self.path).parent if self.path else Path.home()
        folder = None
        if importing:
            chosen = QFileDialog.getExistingDirectory(self, "Choose the companion app folder", str(start))
            if not chosen:
                return
            folder = Path(chosen).resolve()
            start = folder / "run.sh" if (folder / "run.sh").is_file() else folder
        path, _ = QFileDialog.getOpenFileName(self, "Choose the startup script or Linux app", str(start))
        if not path:
            return
        if companions.managed(path):
            folder = None
        if folder:
            companions.import_paths(folder, path)
        else:
            companions.command(path)
        if path != self.path or folder != self.folder:
            self._select(path, folder=folder)

    @staticmethod
    def _suggest(path):
        stem = path.parent.name if path.stem.lower() in ("run", "main", "start", "launch") else path.stem
        return stem.replace("_", " ")[:48] or "Companion app"

    def collect(self, data):
        raw = self.path
        if not raw:
            data.update(companion_path="", companion_name="")
            return True
        try:
            entry = Path(raw).expanduser()
            if self.folder:
                path = self._import(entry)
                if not path:
                    return False
                self._select(path, self.name.text().strip() or self._suggest(entry))
            else:
                path = str(entry)
                if path != self.original:
                    companions.command(path)
            data.update(companion_path=path, companion_name=self.name.text().strip() or self._suggest(entry))
            return True
        except (ValueError, RuntimeError, OSError) as exc:
            NAGOMessageBox.warning(self, "Companion App", html.escape(str(exc)))
            return False

    def _import(self, entry):
        companions.command(entry)
        source, relative = companions.import_paths(self.folder, entry)
        target = companions.storage() / source.name
        if target.exists():
            existing = target / relative
            choices = ["Cancel", "Copy separately"]
            message = f"NAGO already has a folder named <b>{html.escape(target.name)}</b>."
            if existing.is_file() and companions.managed(existing):
                choices.append("Reuse")
                message += f"<br><br>Reuse {html.escape(str(existing))} or keep a separate copy?"
            else:
                message += "<br><br>Import into a separate folder?"
            box = NAGOMessageBox("question", "Import Companion", message, self,
                                 buttons=tuple(choices), default_button=choices[-1])
            box.exec()
            choice = box.result_label()
            if choice == "Reuse":
                companions.command(existing)
                return str(existing)
            if choice != "Copy separately":
                return
        progress = _CopyDialog(self)
        worker = _Import(source, entry)
        worker.completed.connect(progress.finish)
        worker.finished.connect(worker.deleteLater)
        QTimer.singleShot(0, lambda: worker.start_or_fail(lambda msg: progress.finish("", msg)))
        progress.exec()
        if progress.error:
            raise OSError(progress.error)
        return progress.path
