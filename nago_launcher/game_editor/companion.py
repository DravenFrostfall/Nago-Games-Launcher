"""One optional, independent Linux application shortcut per game."""
import html
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget

from .. import companions
from ..threads import _NAGOThread
from ..widgets import NAGOChoiceBar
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


class CompanionField(QWidget):
    def __init__(self, editor):
        super().__init__()
        game = editor.game
        self.original = game.get("companion_path") or ""
        self.folder = None
        self.mode = NAGOChoiceBar(("Import", "Link"), current=int(bool(self.original)), height=24)
        self.mode.setFixedWidth(200)
        self.mode.button(0).setToolTip("Copy a whole app folder into NAGO when you save.")
        self.mode.button(1).setToolTip("Run the original app where it is. No files are copied.")
        self.mode.changed.connect(self._mode_changed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.name = QLineEdit(game.get("companion_name") or "")
        self.name.setPlaceholderText("App name")
        self.name.setMaxLength(48)
        self.name.setToolTip("Name shown below Launch in the right-click menu.")
        self.path = QLineEdit(self.original)
        self.path.setClearButtonEnabled(True)
        self.path.setCursorPosition(0)
        self.path.setPlaceholderText("Script or Linux executable")
        self.path.setToolTip("Launch independently of the game. Clear this field to remove only the shortcut.")
        self.path.textEdited.connect(self._typed)
        self.path.editingFinished.connect(lambda: self._mode_changed(self.mode.current(), reset=False))
        for field in (self.name, self.path):
            field.setObjectName("dlgInput")
        row.addWidget(self.name, 1)
        row.addWidget(self.path, 2)
        browse = QPushButton("Browse…")
        browse.setObjectName("secondary")
        browse.setAutoDefault(False)
        browse.clicked.connect(self._browse)
        row.addWidget(browse)

    def _mode_changed(self, mode, reset=True):
        if reset:
            self.folder = None
        try:
            if not mode and self.path.text() and companions.managed(Path(self.path.text()).expanduser()):
                self.mode.setCurrent(1)
        except (OSError, RuntimeError):
            pass  # Report inaccessible paths when saving.

    def _typed(self, text):
        self.folder = None

    def _browse(self):
        try:
            self._pick()
        except (ValueError, RuntimeError, OSError) as exc:
            NAGOMessageBox.warning(self, "Companion App", html.escape(str(exc)))

    def _pick(self):
        start = Path(self.path.text()).expanduser().parent if self.path.text() else Path.home()
        folder = None
        if self.mode.current() == 0:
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
            self.mode.setCurrent(1)
        self.folder = folder
        self.path.setText(path)
        self.path.setCursorPosition(0)
        if not self.name.text().strip():
            self.name.setText(self._suggest(Path(path)))

    @staticmethod
    def _suggest(path):
        stem = path.parent.name if path.stem.lower() in ("run", "main", "start", "launch") else path.stem
        return stem.replace("_", " ")[:48] or "Companion app"

    def collect(self, data):
        raw = self.path.text().strip()
        if not raw:
            data.update(companion_path="", companion_name="")
            return True
        try:
            entry = Path(raw).expanduser()
            if self.mode.current() == 0 and not companions.managed(entry):
                path = self._import(entry)
                if not path:
                    return False
                self.path.setText(path)
                self.mode.setCurrent(1)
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
        folder = self.folder or QFileDialog.getExistingDirectory(
            self, "Choose the entire app folder to copy", str(entry.parent))
        if not folder:
            return
        source, relative = companions.import_paths(folder, entry)
        target = companions.storage() / source.name
        existing = target / relative
        choices = ["Cancel"]
        message = f"Copy the entire folder into NAGO?<br><br>{html.escape(str(source))}"
        if target.exists():
            message = f"NAGO already has a folder named <b>{html.escape(target.name)}</b>."
            choices.append("Copy separately")
            if existing.is_file() and companions.managed(existing):
                choices.append("Reuse")
                message += f"<br><br>Reuse {html.escape(str(existing))} or keep a separate copy?"
            else:
                message += "<br><br>Import into a separate folder?"
        else:
            choices.append("Import")
        box = NAGOMessageBox("question", "Import Companion", message, self,
                             buttons=tuple(choices), default_button=choices[-1])
        box.exec()
        choice = box.result_label()
        if choice == "Reuse":
            companions.command(existing)
            return str(existing)
        if choice not in ("Import", "Copy separately"):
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
