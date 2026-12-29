"""Save backup UI pieces: raw-copy backups for custom paths, the backup
versions window (with delete), the save list view and the custom paths
dialog. Everything that runs Ludusavi lives in backup_engine."""

import os
import re as _re
import shutil
import subprocess
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QRect, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QListWidget, QListWidgetItem, QMenu, QPushButton, QSizePolicy, QStyle,
    QStyledItemDelegate, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .common import (
    _fmt_stamp_short, _home_short, _human_size, NAGO_MANUAL_BACKUPS,
)
from .logs import _NAGOLog
from .db import db_con, db_get_game
from .theme import _t
from .icons import ON_ACCENT, ph_icon
from .widgets_base import _ResizableDialog, LeftDoubleClickList, NAGOMessageBox
from .menus import _make_menu_row, _menu_stylesheet
from .threads import _NAGOThread
from . import tooltips as tips


def ludusavi_folder_name(title: str) -> str:
    """The folder Ludusavi keeps a title's backups in (its own rules, 0.31)."""
    name = "".join("_" if c in '\\/:*?"<>|\0' else c for c in title)
    if name.startswith("."):
        name = "_" + name[1:]
    if name.endswith("."):
        name = name[:-1] + "_"
    if not name.strip("_"):
        import base64
        name = "ludusavi-renamed-" + base64.b64encode(title.encode()).decode().replace("/", "_")
    return name


def _safe_name(title: str) -> str:
    """A folder name for NAGO's own copies. Not Ludusavi's rules: old copies in
    gamesaves/manual were filed under this, so it has to stay as it is."""
    invalid = '\\/:*?"<>|\0'
    name = "".join("_" if c in invalid else c for c in title)
    return name.rstrip(" .")


def legacy_title_users(game: dict, title: str) -> "list[str] | None":
    """Other entries (library and History) whose saves match the same
    Ludusavi title as `title`, so share its folder in the old shared backup
    roots. [] = only this game's; None = the library couldn't be read.

    The old roots keep one folder per title, so a backup there belongs to
    every entry matched to that title. Codex's safety pass refused every
    delete there ("may belong to another game") even when no other entry
    could; this is the check the code had before, with History added."""
    want = ludusavi_folder_name(title or "").casefold()
    if not title:
        return None
    gid = game.get("id")
    key = str(game.get("backup_key") or gid or "")
    try:
        con = db_con()
        try:
            rows = [r for r in con.execute(
                "SELECT id, name, ludusavi_title, backup_key FROM games")
                if r[0] != gid]
            rows += list(con.execute(
                "SELECT NULL, name || ' (in History)', ludusavi_title, backup_key FROM history"))
        finally:
            con.close()
    except Exception as e:
        _NAGOLog.session(f"[warn] legacy_title_users: {e}")
        return None
    out = []
    for _id, name, ltitle, bkey in rows:
        if key and str(bkey or "") == key:
            continue        # this game's own History record
        mine = (ltitle or "").strip() or (name or "").strip()
        if ludusavi_folder_name(mine).casefold() == want:
            out.append(name or "another entry")
    return out


def _legacy_refusal(game: dict, versions: list, root: "str | None" = None) -> str:
    """'' when the legacy (shared-root) backups in `versions` (all roots, or
    just `root`) are this game's alone; otherwise the message to show."""
    titles = {v.get("title") for v in versions
              if v.get("legacy") and (root is None or v["root"] == root)}
    for t in titles:
        users = legacy_title_users(game, t or "")
        if users is None:
            return "The library couldn't be read to check who else uses this backup."
        if users:
            return (f"This backup is in the old shared backup folder under the title "
                    f"\"{t}\", which {', '.join(users)} also matches. Change one "
                    f"entry's save match (Edit → Save backups) first.")
    return ""


def _db_load_game(game_id) -> dict:
    """Re-read a game row from the DB by id. Returns a fresh dict, or empty dict on failure.
    Used by backup/restore workers to get the latest exe_path regardless of UI state."""
    if not game_id:
        return {}
    try:
        return db_get_game(game_id) or {}
    except Exception as e:
        _NAGOLog.session(f"[warn][ludusavi] _db_load_game({game_id}): {e}")
    return {}


class VersionSizeWorker(_NAGOThread):
    """File count + size of each backup version in one folder, one at a
    time: sized(name, count, bytes) per version, (name, -1, -1) when it
    can't be read, so the row shows "size unavailable" instead of hanging."""
    sized = pyqtSignal(str, int, int)

    def __init__(self, game: dict, title: str, root: str, names: list, parent=None):
        super().__init__(parent)
        self._game, self._title, self._root = dict(game or {}), title, root
        self._names = list(names)

    def _measure(self, name: str) -> tuple:
        from . import backup_engine
        return backup_engine.version_size(self._game, self._title, self._root, name)

    def run(self):
        for name in self._names:
            if self.isInterruptionRequested():
                break
            try:
                c, b = self._measure(name)
                self.sized.emit(name, c, b)
            except Exception:
                self.sized.emit(name, -1, -1)


class RawSizeWorker(VersionSizeWorker):
    """The same for Custom paths backups, which are plain folders."""

    def _measure(self, name: str) -> tuple:
        sizes = [f.stat().st_size for f in _kept(Path(self._root) / name)]
        return len(sizes), sum(sizes)


class RestoreVersionPickerDialog(_ResizableDialog):
    """
    "Show backups": every ludusavi backup of one game, newest first — from the
    manual and the auto folder in one list (tagged when both exist). Restore
    the selected one (button or left double-click), move one to the Trash
    (Delete — the differentials built on it go with it), or every backup of
    the game (Delete all). Always shown, even for a single backup, so it can
    be used just to look. File count and size fill in per row as
    VersionSizeWorker returns them.

    versions: dicts with name / when / locked / root. root_labels: root →
    "Manual" / "Auto". After exec: chosen() is (root, backup id, title) when
    accepted; deleted_any says whether anything went to the Trash.
    """
    _size_worker = VersionSizeWorker

    def __init__(self, parent, game_name: str, title: str, versions: list,
                 overwrite_count: int = -1, root_labels: "dict | None" = None,
                 game: "dict | None" = None):
        super().__init__(parent)
        self._game = dict(game or {})
        self._overwrite_count = int(overwrite_count)
        self._game_name = game_name
        self._title = title
        self._versions = list(versions)
        self._labels = dict(root_labels or {})
        # Folders whose backups can be restored but not deleted here.
        self._previous = {v["root"] for v in versions if v.get("recovery") or v.get("read_only")}
        self._tagged = bool(self._previous) or len({v.get("root", "") for v in self._versions}) > 1
        self._size_workers = []
        self.deleted_any = False

        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        _min_w = 560 + self._SHADOW * 2
        _min_h = 300 + self._SHADOW * 2
        self.setMinimumSize(_min_w, _min_h)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root_frame = QFrame()
        root_frame.setObjectName("dialogRoot")
        outer.addWidget(root_frame)

        lay = QVBoxLayout(root_frame)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(10)

        title_lbl = QLabel(f"Backups of {game_name}")
        title_lbl.setObjectName("dlgTitle")
        title_lbl.setWordWrap(True)
        lay.addWidget(title_lbl)

        if self._overwrite_count > 0:
            _sub_txt = (f"Restoring one replaces {self._overwrite_count} existing "
                        f"save file(s).")
        elif self._overwrite_count == 0:
            _sub_txt = "No save files exist yet, so restoring overwrites nothing."
        else:
            _sub_txt = "NAGO checks for existing saves after you choose a version."
        if any(v.get("read_only") for v in versions):
            _sub_txt += " Old shared backups are read-only."
        elif self._previous:
            _sub_txt += " Backups from previous installations are read-only."
        else:
            _sub_txt += " Deleted backups go to the Trash."
        sub = QLabel(_sub_txt)
        sub.setWordWrap(True)
        lay.addWidget(sub)

        self._list = LeftDoubleClickList()
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 QSizePolicy.Policy.Expanding)
        self._fill()
        self._list.itemDoubleClicked.connect(lambda *_: self.accept())
        lay.addWidget(self._list)

        lay.addSpacing(6)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._del_btn = QPushButton("  Delete")
        self._del_btn.setObjectName("secondary")
        self._del_btn.setIcon(ph_icon("trash", 18))
        self._del_btn.setToolTip(tips.BK_DELETE)
        self._del_btn.clicked.connect(self._on_delete)
        self._del_all_btn = QPushButton("  Delete all")
        self._del_all_btn.setObjectName("secondary")
        self._del_all_btn.setIcon(ph_icon("trash", 18))
        self._del_all_btn.setToolTip(tips.BK_DELETE_ALL)
        self._del_all_btn.clicked.connect(self._on_delete_all)
        self._del_all_btn.setEnabled(bool(self._deletable()))
        if self._previous:
            self._list.currentRowChanged.connect(self._sync_delete)
            self._sync_delete()
        btn_close = QPushButton("  Close")
        btn_close.setObjectName("secondary")
        btn_close.setIcon(ph_icon("x", 22))
        self._restore_btn = QPushButton("  Restore")
        self._restore_btn.setObjectName("primary")
        self._restore_btn.setIcon(ph_icon("arrows-counter-clockwise", 18, ON_ACCENT))
        btn_close.clicked.connect(self.reject)
        self._restore_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._del_btn)
        btn_row.addWidget(self._del_all_btn)
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        btn_row.addWidget(self._restore_btn)
        lay.addLayout(btn_row)

        # Use a stable default height regardless of how many versions exist.
        row_h = self._list.sizeHintForRow(0)
        if row_h <= 0:
            row_h = 28
        self._list.setMinimumHeight(2 * row_h + 10)
        _w, _h = 620 + self._SHADOW * 2, 190 + self._SHADOW * 2 + 8 * row_h
        self._setup_resize("restore_picker_size", _w, _h, pair=True)
        self._start_sizing()

    # ── rows ──
    def _fill(self):
        self._list.clear()
        self._row_base = {}
        for v in self._versions:
            tag = self._tag(v)
            base = (f"{tag}   ·   " if tag else "") + self._base_text(v)
            vt = v.get("title") or self._title
            if vt != self._title:
                base += f"   ·   as {vt}"
            it = QListWidgetItem(f"{base}      …")
            # Different matches can both have an initial backup named ".".
            key = (v.get("root", ""), v["name"], vt)
            it.setData(Qt.ItemDataRole.UserRole, key)
            self._list.addItem(it)
            self._row_base[key] = base
        if self._list.count():
            self._list.setCurrentRow(0)

    def _tag(self, v: dict) -> str:
        return self._labels.get(v.get("root", ""), "") if self._tagged else ""

    def _row_of(self, key) -> "QListWidgetItem | None":
        for i in range(self._list.count()):
            it = self._list.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == key:
                return it
        return None

    @staticmethod
    def _base_text(v: dict) -> str:
        when = v.get("when")
        if when is not None:
            date_str = when.strftime("%b %d, %Y · %H:%M")
            age      = RestoreVersionPickerDialog._age_str(when)
            head     = f"{date_str}   ({age})"
        else:
            head = "unknown date"
        if v.get("locked"):
            head += "   ·   locked"
        return head

    @staticmethod
    def _age_str(when) -> str:
        from datetime import datetime as _dt
        try:
            now  = _dt.now(when.tzinfo)
            secs = (now - when).total_seconds()
        except Exception:
            return "?"
        if secs < 0:
            return "just now"
        mins = secs / 60
        if mins < 1:
            return "just now"
        if mins < 60:
            return f"{int(mins)} min ago"
        hrs = mins / 60
        if hrs < 24:
            return f"{int(hrs)} h ago"
        days = hrs / 24
        if days < 30:
            return f"{int(days)} d ago"
        return when.strftime("%b %d, %Y")

    # ── sizes, one worker per backup folder ──
    def _start_sizing(self):
        by_root: dict = {}
        for v in self._versions:
            key = (v.get("root", ""), v.get("title") or self._title)
            by_root.setdefault(key, []).append(v["name"])
        for (root, vt), names in by_root.items():
            w = self._size_worker(self._game, vt, root, names)
            w.sized.connect(lambda n, c, b, r=root, t=vt: self._on_sized((r, n, t), c, b))
            w.finished.connect(w.deleteLater)
            self._size_workers.append(w)
            w.start()

    def _on_sized(self, key, count: int, total_bytes: int):
        it = self._row_of(key)
        if it is None:
            return
        base = self._row_base.get(key, "")
        if count < 0 or total_bytes < 0:
            tail = "size unavailable"
        else:
            mb = total_bytes / (1024 * 1024)
            tail = f"{count} file(s) · {mb:.1f} MB"
        it.setText(f"{base}      {tail}")

    # ── delete ──
    def _selected(self):
        it = self._list.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it is not None else None

    def _sync_delete(self):
        key = self._selected()
        self._del_btn.setEnabled(bool(key) and key[0] not in self._previous)

    def _deletable(self) -> list:
        """What Delete all takes."""
        return [] if self._previous else self._versions

    def _delete_plan(self, root: str, title: str, name: str) -> dict:
        return backup_delete_plan(root, title, name)

    def _delete_version(self, root: str, title: str, name: str) -> str:
        return delete_backup_version(root, title, name, self._game)

    def _backup_folders(self, pairs: list) -> list:
        return [f for f in (ludusavi_backup_folder(r, t) for r, t in pairs) if f is not None]

    def _delete_folders(self, folders: list) -> str:
        return delete_all_backups(folders)

    def _on_delete(self):
        key = self._selected()
        if not key or key[0] in self._previous:
            return
        root, name, vt = key
        why = _legacy_refusal(self._game, [v for v in self._versions
                                           if (v.get("title") or self._title) == vt], root)
        if why:
            NAGOMessageBox.warning(self, "Shared Backup", why)
            return
        plan = self._delete_plan(root, vt, name)
        if plan.get("error"):
            NAGOMessageBox.warning(self, "Delete Backup", plan["error"])
            return
        it = self._list.currentItem()
        what = self._row_base.get(key, name)
        extra = len(plan["names"]) - 1
        msg = f"Move this backup to the Trash?\n\n{what}"
        if extra:
            msg += (f"\n\n{extra} later backup(s) only store changes on top of it, "
                    f"so they go to the Trash with it.")
        if plan.get("only"):
            msg += "\n\nIt's the last one in this folder, so the whole folder goes."
        if not NAGOMessageBox.confirm_delete(self, "Delete Backup", msg):
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            err = self._delete_version(root, vt, name)
        finally:
            QApplication.restoreOverrideCursor()
        if err:
            NAGOMessageBox.warning(self, "Delete Backup", err)
            return
        self.deleted_any = True
        gone = set(plan["names"])
        self._versions = [v for v in self._versions
                          if not (v.get("root", "") == root and v["name"] in gone
                                  and (v.get("title") or self._title) == vt)]
        row = self._list.row(it) if it is not None else 0
        for n in gone:
            r = self._row_of((root, n, vt))
            if r is not None:
                self._list.takeItem(self._list.row(r))
        if not self._list.count():
            self.reject()
            return
        self._list.setCurrentRow(min(row, self._list.count() - 1))

    def _on_delete_all(self):
        versions = self._deletable()
        if not versions:
            return
        why = _legacy_refusal(self._game, versions)
        if why:
            NAGOMessageBox.warning(self, "Shared Backups", why)
            return
        pairs = sorted({(v.get("root", ""), v.get("title") or self._title)
                        for v in versions})
        folders = self._backup_folders(pairs)
        if not folders:
            return
        n = len(versions)
        where = " and ".join(self._labels.get(str(f.parent), "") or str(f.parent)
                             for f in folders) if self._tagged else ""
        msg = (f"Move all {n} backup(s) of {self._game_name} to the Trash?"
               + (f"\n\nFrom both folders: {where}." if where else ""))
        if not NAGOMessageBox.confirm_delete(self, "Delete All Backups", msg):
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            err = self._delete_folders(folders)
        finally:
            QApplication.restoreOverrideCursor()
        if err:
            NAGOMessageBox.warning(self, "Delete All Backups", err)
        self.deleted_any = True
        self.reject()

    def chosen(self) -> tuple:
        return self._selected() or ("", "", "")

    def chosen_backup_id(self) -> str:
        return self.chosen()[1]

    def reject(self):
        self._stop_worker()
        super().reject()

    def accept(self):
        if not self._selected():
            return
        self._stop_worker()
        super().accept()

    def _stop_worker(self):
        ws, self._size_workers = self._size_workers, []
        for w in ws:
            try:
                # Bound the wait on the UI thread while an in-flight preview finishes.
                w.requestInterruption()
                w.stop_safely(150)
            except Exception:
                pass


class RawBackupPicker(RestoreVersionPickerDialog):
    """The same window for Custom paths: raw_versions(), plain folders."""
    _size_worker = RawSizeWorker

    def __init__(self, parent, game: dict, versions: list):
        name = game.get("name", "")
        self._mixed = len({v["kind"] for v in versions}) > 1 or any(
            v["kind"] == "before" for v in versions)
        self._folder = raw_name(game)
        super().__init__(parent, name, name, versions, game=game)
        self._tagged = False        # one place, so Delete all names no folders
        self._del_btn.setToolTip(tips.BK_DELETE_ONE)

    def _tag(self, v):
        if v.get("read_only"):
            return "Old copy"
        tags = [_KIND_LABELS[v["kind"]]] if self._mixed else []
        if v.get("folder", self._folder) != self._folder:
            tags.append(v["folder"])         # backed up under an earlier name
        return "   ·   ".join(tags)

    def _deletable(self):
        return [v for v in self._versions if not v.get("read_only")]

    def _delete_plan(self, root, title, name):
        return {"names": [name]}

    def _delete_version(self, root, title, name):
        return raw_delete(self._game, [Path(root) / name])

    def _backup_folders(self, pairs):
        return [Path(v["root"]) / v["name"] for v in self._deletable()]

    def _delete_folders(self, folders):
        return raw_delete(self._game, folders)


# ── Deleting ludusavi backups (to the Trash) ────────────────────────────────
# Ludusavi has no delete command. Its own retention does it by dropping the
# backup's entry from the game folder's mapping.yaml; the next backup then
# removes any backup-* folder the index no longer names. NAGO does the same,
# but moves the files to the Trash instead (restorable). mapping.yaml is the
# block YAML ludusavi writes: each full backup a "  - name:" item under
# "backups:", its differentials "      - name:" items under "    children:".
# Anything that doesn't look like that is refused, never guessed at; after the
# edit ludusavi itself must read the index back, or the edit is undone.
_MAP_ITEM_RE = _re.compile(r"^( *)- name: *(.*?)\s*$")


def ludusavi_backup_folder(root: str, title: str) -> "Path | None":
    """<root>/<title folder> when it holds a ludusavi index, else None."""
    if not (root and title):
        return None
    p = Path(root) / ludusavi_folder_name(title)
    return p if (p / "mapping.yaml").is_file() else None


def _trash_only(path) -> str:
    """Move to the desktop Trash with gio. '' on success, else why not — never
    falls back to a hard delete (unlike _trash_or_delete_path)."""
    gio = shutil.which("gio")
    if not gio:
        return "gio isn't installed, so NAGO can't move files to the Trash"
    try:
        r = subprocess.run([gio, "trash", str(path)], capture_output=True,
                           text=True, timeout=60)
    except Exception as e:
        return str(e)
    return "" if r.returncode == 0 else (r.stderr.strip() or f"gio exit {r.returncode}")


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def _mapping_entries(lines: list) -> "list | None":
    """The backups in a mapping.yaml, as dicts: name, kind ('full'/'diff'),
    start/end line (end exclusive), locked, parent (full's index for a diff),
    children (diff indexes for a full). None when the layout isn't the one
    ludusavi writes."""
    try:
        b0 = next(i for i, l in enumerate(lines) if l.rstrip() == "backups:")
    except StopIteration:
        return None
    entries, cur_full = [], None
    i = b0 + 1
    while i < len(lines):
        l = lines[i]
        if l.strip() and not l.startswith(" "):
            break                                   # next top-level key
        m = _MAP_ITEM_RE.match(l)
        if m and len(m.group(1)) in (2, 6):
            ind = len(m.group(1))
            if ind == 6 and cur_full is None:
                return None
            j = i + 1
            while j < len(lines) and (not lines[j].strip()
                                      or len(lines[j]) - len(lines[j].lstrip(" ")) > ind):
                j += 1                              # a full's block includes its children
            e = {"name": _unquote(m.group(2)), "kind": "full" if ind == 2 else "diff",
                 "start": i, "end": j, "locked": False, "parent": None, "children": []}
            # Own "locked: true" only — at the entry's own key indent.
            key_ind = " " * (ind + 2)
            for k in range(i + 1, j):
                if lines[k].startswith(key_ind + "children:"):
                    break
                if lines[k].rstrip() == key_ind + "locked: true":
                    e["locked"] = True
            if ind == 2:
                cur_full = len(entries)
            else:
                e["parent"] = cur_full
                entries[cur_full]["children"].append(len(entries))
            entries.append(e)
            i = i + 1 if ind == 2 else j
            continue
        i += 1
    return entries if entries else None


def _linked_backup(folder: Path) -> bool:
    # A linked title can point at a different installation's only backup.
    return (folder.parent.is_symlink() or folder.is_symlink()
            or (folder / "mapping.yaml").is_symlink())


def backup_delete_plan(root: str, title: str, name: str) -> dict:
    """What deleting one backup takes: {'error'} or {'names': [the backup and
    the differentials built on it], 'only': True when nothing would be left
    in this folder}. Locked backups (or a full one with a locked
    differential) are refused, like ludusavi's own retention does."""
    folder = ludusavi_backup_folder(root, title)
    if folder is None:
        return {"error": "This backup's folder wasn't found."}
    if _linked_backup(folder):
        return {"error": "Linked backups are read-only in NAGO."}
    try:
        lines = (folder / "mapping.yaml").read_text(encoding="utf-8").splitlines()
    except OSError as e:
        return {"error": f"Couldn't read the backup index: {e}"}
    entries = _mapping_entries(lines)
    if entries is None:
        return {"error": "The backup index isn't in a layout NAGO knows, so it "
                         "won't edit it. Use Delete all, or ludusavi itself."}
    idx = next((k for k, e in enumerate(entries) if e["name"] == name), None)
    if idx is None:
        return {"error": f"Backup {name} isn't in the index."}
    e = entries[idx]
    names = [name] + [entries[c]["name"] for c in e["children"]]
    if any(n != "." and (not n or n == ".." or Path(n).name != n) for n in names):
        return {"error": "The index contains an unsafe backup path."}
    if e["locked"] or any(entries[c]["locked"] for c in e["children"]):
        return {"error": "This backup is locked in ludusavi (or one built on it "
                         "is), so it isn't deleted. Unlock it in ludusavi first."}
    return {"names": names, "only": len(names) == len(entries), "folder": folder}


def delete_backup_version(root: str, title: str, name: str, game: "dict | None" = None) -> str:
    """Move one backup (and the differentials built on it) to the Trash and
    drop it from mapping.yaml. A copy of the index goes to the Trash too.
    '' on success, else the reason; nothing is changed on failure."""
    plan = backup_delete_plan(root, title, name)
    if plan.get("error"):
        return plan["error"]
    if plan["only"]:
        return delete_all_backups([plan["folder"]])
    folder: Path = plan["folder"]
    mp = folder / "mapping.yaml"
    original = mp.read_text(encoding="utf-8")
    lines = original.splitlines()
    entries = _mapping_entries(lines)
    idx = next(k for k, e in enumerate(entries) if e["name"] == name)
    e = entries[idx]
    drop = set(range(e["start"], e["end"]))
    new = [l for k, l in enumerate(lines) if k not in drop]
    if e["kind"] == "diff":
        par = entries[e["parent"]]
        if len(par["children"]) == 1:              # its last differential
            for k in range(par["start"], par["end"]):
                if lines[k].rstrip() == "    children:":
                    pos = k - sum(1 for d in drop if d < k)
                    new[pos] = "    children: []"
                    break
    files = []
    for n in plan["names"]:
        if n == ".":
            # The first, legacy-style backup lives loose in the game folder.
            files += [p for p in folder.iterdir()
                      if p.name.startswith("drive-") or p.name.startswith("registry.")]
        else:
            p = folder / n
            if p.exists():
                files.append(p)
    keep = folder / f"mapping (before deleting {name}).yaml"
    try:
        keep.write_text(original, encoding="utf-8")
        mp.write_text("\n".join(new) + "\n", encoding="utf-8")
    except OSError as e:
        try:
            mp.write_text(original, encoding="utf-8")
            keep.unlink(missing_ok=True)
        except OSError:
            pass
        return f"Couldn't update the backup index: {e}"

    def _undo(msg):
        try:
            mp.write_text(original, encoding="utf-8")
            keep.unlink(missing_ok=True)
        except OSError:
            pass
        return msg

    # Ludusavi must still read the index, and without this backup.
    from . import backup_engine
    err = ""
    try:
        left = backup_engine.backup_names(game or {}, title, root)
    except Exception as e:
        left, err = set(), str(e)
    if not left or set(plan["names"]) & left:
        return _undo("Ludusavi didn't accept the edited backup index, so nothing "
                     "was deleted." + (f" ({err})" if err else ""))
    for k, p in enumerate(files):
        why = _trash_only(p)
        if why and k == 0:
            return _undo(f"Couldn't move {p.name} to the Trash: {why}. Nothing was deleted.")
        if why:
            # Part of it is already in the Trash: keep the index edited (the
            # backup is gone either way); ludusavi removes the leftover
            # backup-* folder on its next backup.
            return (f"Couldn't move {p.name} to the Trash: {why}. The backup is "
                    f"removed from the list; that leftover folder isn't.")
    _trash_only(keep)
    _NAGOLog.session(f"[backups] '{title}': moved {', '.join(plan['names'])} to the Trash ({root})")
    return ""


def delete_all_backups(folders: list) -> str:
    """Move whole ludusavi game folders (index included) to the Trash.
    '' on success, else the reason."""
    if any(_linked_backup(f) for f in folders):
        return "Linked backups are read-only in NAGO."
    for f in folders:
        why = _trash_only(f)
        if why:
            return f"Couldn't move {f} to the Trash: {why}"
        _NAGOLog.session(f"[backups] moved {f} to the Trash")
    return ""


# ── Custom paths backups ──────────────────────────────────────────────────────
# games/<key>/custom/<game name>/<date time>[ on exit| before restore]/<each save path's own name>
# The key keeps two games with the same name apart, as it does for Ludusavi.
_RAW_LIMIT = 100                  # kept per kind, the same as Ludusavi
_RAW_LIMIT_BEFORE = 10            # copies made before a restore, like recovery points
_RAW_FMT = "%Y-%m-%d %H.%M.%S"
_RAW_RE = _re.compile(r"(\d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d)( on exit| before restore)?(?: \(\d+\))?")
_KIND_LABELS = {"manual": "Manual", "auto": "On exit", "before": "Before restore"}
_KIND_SUFFIX = {"manual": "", "auto": " on exit", "before": " before restore"}
_ORIGINS = ".nago-paths.json"     # in each backup: where every item in it came from


def raw_root(game):
    from .backup_engine import backup_root
    return backup_root(game).parent / "custom"


def raw_name(game) -> str:
    """The game's folder name for its backups."""
    name = _safe_name((game.get("name") or "").strip()).lstrip(". ")
    return name.encode()[:200].decode(errors="ignore").rstrip(" .") or "Game"


def _raw_folder(parent: Path, when, kind: str) -> Path:
    """A free folder for a backup made at `when`."""
    name = when.strftime(_RAW_FMT) + _KIND_SUFFIX[kind]
    folder, n = parent / name, 2
    while folder.exists() or folder.is_symlink():
        folder, n = parent / f"{name} ({n})", n + 1
    return folder


def _real_dirs(folder: Path) -> list:
    try:
        return [p for p in folder.iterdir() if p.is_dir() and not p.is_symlink()]
    except (FileNotFoundError, NotADirectoryError):
        return []


def _raw_old(game) -> list:
    """What the layout before 25 Dec 2026 left: raw/current and raw/previous."""
    root = raw_root(game).parent / "raw"
    if root.is_symlink():
        return []
    return [p for p in _real_dirs(root)
            if p.name in ("current", "previous") and any(p.iterdir())]


def _raw_list(game) -> list:
    import datetime
    root = raw_root(game)
    if root.is_symlink():
        raise OSError("Unsafe backup folder.")

    def entry(path, when=None, kind="manual", **more):
        when = when or datetime.datetime.fromtimestamp(path.stat().st_mtime)
        return dict(root=str(path.parent), name=path.name, when=when, kind=kind, **more)

    found = [entry(p) for p in _raw_old(game)]
    for game_dir in _real_dirs(root):
        for p in _real_dirs(game_dir):
            m = _RAW_RE.fullmatch(p.name)
            if m is None:
                continue                    # not one of NAGO's
            try:
                when = datetime.datetime.strptime(m[1], _RAW_FMT)
            except ValueError:
                continue
            kind = next(k for k, suffix in _KIND_SUFFIX.items() if suffix == (m[2] or ""))
            found.append(entry(p, when, kind, folder=game_dir.name))
    # Older still: one copy filed under the title alone. It may be another
    # game's, so it can be restored but not deleted from here.
    title = _safe_name((game.get("name") or "").strip())
    old = NAGO_MANUAL_BACKUPS / title
    if title and old.is_dir() and not old.is_symlink() and any(old.iterdir()):
        found.append(entry(old, read_only=True))
    return sorted(found, key=lambda v: (v["when"], v["name"]), reverse=True)


def _raw_adopt(game) -> None:
    """Move raw/current and raw/previous into the dated layout. Call with the
    game's lock held."""
    import datetime
    old = _raw_old(game)
    if not old:
        return
    parent = raw_root(game) / raw_name(game)
    if raw_root(game).is_symlink() or parent.is_symlink():
        return
    parent.mkdir(parents=True, exist_ok=True)
    for p in old:
        when = datetime.datetime.fromtimestamp(p.stat().st_mtime)
        p.rename(_raw_folder(parent, when, "manual"))
    try:
        old[0].parent.rmdir()
    except OSError:
        pass                                # something else is in there


def raw_versions(game) -> list:
    """The Custom paths backups, newest first: {root, name, when, kind}, the
    files being in root/name."""
    from .backup_engine import _lock_for
    lock = _lock_for(game)
    # Called from the UI: never wait for a backup that is running.
    if lock.acquire(blocking=False):
        try:
            _raw_adopt(game)
        except OSError as e:
            _NAGOLog.session(f"[backups] couldn't move old custom backups: {e}")
        finally:
            lock.release()
    return _raw_list(game)


def _version_path(v: dict) -> Path:
    return Path(v["root"]) / v["name"]


def raw_source(game):
    """The newest backup's folder, or None. An old copy filed by title alone
    may be another game's, and one made before a restore holds the saves that
    were just replaced: both only count when there is nothing else."""
    found = sorted(_raw_list(game), key=lambda v: (bool(v.get("read_only")), v["kind"] == "before"))
    return _version_path(found[0]) if found else None


def raw_delete(game, folders) -> str:
    """Move Custom paths backups to the Trash. '' on success, else why not."""
    from .backup_engine import _lock_for
    with _lock_for(game):
        own = {_version_path(v) for v in _raw_list(game) if not v.get("read_only")}
        if not own.issuperset(folders):
            return "That backup is no longer there."
        why = delete_all_backups(folders)
        for parent in {f.parent for f in folders}:
            try:
                parent.rmdir()              # the game's folder, once empty
            except OSError:
                pass
        return why


def _same_file(a: Path, b: Path) -> bool:
    import filecmp
    try:
        return a.stat().st_size == b.stat().st_size and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _kept(folder: Path):
    """The save files in a backup, without NAGO's own note."""
    return (f for f in _files(folder) if f != folder / _ORIGINS)


def _origins(folder: Path) -> dict:
    """{item: where it was backed up from}. {} for a backup made before 29 Dec
    2026, which only has the names."""
    import json
    try:
        noted = json.loads((folder / _ORIGINS).read_text())
        return {k: Path(v) for k, v in noted.items() if Path(v).is_absolute()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _place(path: Path) -> Path:
    """The same for one place in any of a game's prefixes: a game added again
    gets a new prefix, and its saves are then at the same Windows path in it."""
    _prefix, drive, inside = f"{path}/".partition("/drive_c/")
    return Path("/C:", inside) if drive else path.resolve()


def _raw_same(files: dict, folder: Path, origins: dict) -> bool:
    """The backup in `folder` holds exactly these files ({relative: path}), and
    they came from the same places."""
    try:
        kept = {f.relative_to(folder): f for f in _kept(folder)}
    except (OSError, ValueError):
        return False
    return (kept.keys() == files.keys()
            and all(_place(p) == _place(origins[k])
                    for k, p in _origins(folder).items() if k in origins)
            and all(_same_file(files[k], kept[k]) for k in files))


def _raw_targets(source: Path, paths: list) -> list:
    """[(item in the backup, where it goes, where it came from when that is
    somewhere else)], for the save paths as they are now."""
    live = _absolute(paths)
    origins = _origins(source)
    items = sorted(p for p in source.iterdir() if p.name != _ORIGINS)
    found, taken = [], set()
    by_name = []
    for item in items:
        was = origins.get(item.name)
        if was is None:
            by_name.append((item, None))
            continue
        place = _place(was)
        same = next((p for p in live if p == was or _place(p) == place), None)
        around = next((p for p in live if place.is_relative_to(_place(p))), None)
        inside = [p for p in live if _place(p).is_relative_to(place)]
        if same:
            found.append((item, same, None))
        elif around:                # the list now has a folder around it
            found.append((item, around / place.relative_to(_place(around)), None))
        elif inside:                # the list now has only parts of it
            parts = [(item / _place(p).relative_to(place), p, None) for p in inside]
            found += [part for part in parts if part[0].exists()]
        else:
            by_name.append((item, was))
            continue
        taken.update([same or around] if same or around else inside)
    # Nothing but the name to go by. With a known origin, this is another
    # folder: the game moved, or the path was wrong. The restore prompt asks.
    for item, was in by_name:
        dst = next((p for p in live if p.name == item.name and p not in taken), None)
        if dst:
            found.append((item, dst, was))
    return found


def raw_plan(source: Path, paths: list) -> dict:
    """What restoring `source` would do. Writes nothing.
    copies: [(file in the backup, where it goes)]
    places: [{path, was, backup, live}], a row per item with its newest dates
    extra: files in those folders the backup doesn't have, which stay
    skipped: what the backup has that no save path covers now
    same: everything it would write is already there"""
    copies, places, extra = [], [], []
    for src, dst, was in _raw_targets(source, paths):
        real = dst.resolve()                # write through a picked link, keep the link
        files = [(item, real / item.relative_to(src)) for item in _files(src)]
        for _item, target in files:
            if not target.resolve().is_relative_to(real):
                raise ValueError(f"Save path escapes the selected folder: {target}")
        targets = {target for _item, target in files}
        there = list(_files(real, [])) if real.is_dir() else [real] if real.is_file() else []
        extra += [f for f in there if f not in targets]
        copies += files
        places.append(dict(path=dst, was=was, backup=_newest_mtime(i for i, _t in files),
                           live=_newest_mtime(there)))
    origins = _origins(source)
    used = {item for item, _target in copies}
    left = {f.relative_to(source).parts[0] for f in _kept(source) if f not in used}
    parts = {item.relative_to(source).parts[0] for item in used}
    skipped = [str(origins.get(name, name)) + (" (the rest of it)" if name in parts else "")
               for name in sorted(left)]
    if not copies:
        text = "This backup has none of the current save paths in it."
        if origins:
            text += (" It was made from:\n" + "\n".join(skipped)
                     + "\n\nAdd that under Save paths to restore it.")
        raise ValueError(text)
    return dict(copies=copies, places=places, extra=extra, skipped=skipped,
                same=all(_same_file(item, target) for item, target in copies))


def _absolute(paths) -> list:
    paths = [Path(p).expanduser() for p in paths]
    if not paths or any(not p.is_absolute() or not p.name or ".." in p.parts for p in paths):
        raise ValueError("Choose absolute save paths.")
    return paths


def _save_paths(paths):
    paths = _absolute(paths)
    # A path inside another one is already copied with it. Twice in a backup, the
    # two would be written over each other on restore.
    real = [p.resolve() for p in paths]
    paths = [p for i, p in enumerate(paths)
             if not any(real[i].is_relative_to(r) and (real[i] != r or j < i)
                        for j, r in enumerate(real) if j != i)]
    if len({p.name for p in paths}) != len(paths):
        raise ValueError("Two save paths end in the same name.")
    return paths


def _files(path, links=None):
    """Every file in path. A link is an error, unless `links` is a list: then it
    is added there and left alone, as is a pipe or socket. Following one could
    copy a whole drive (Wine links z: to /)."""
    if path.is_symlink():
        if links is None:
            raise ValueError(f"Unexpected link: {path}")
        links.append(path)
        return
    if path.is_file():
        yield path
    elif path.is_dir():
        for child in path.iterdir():
            yield from _files(child, links)
    elif links is not None and path.exists():
        links.append(path)
    else:
        raise ValueError(f"Missing or unsupported save path: {path}")


def _copy_shared(src: Path, dst: Path) -> None:
    """Copy one backup's file into another backup. On Btrfs and XFS the two share
    the space; changing one later never changes the other."""
    import fcntl
    try:
        with open(src, "rb") as a, open(dst, "wb") as b:
            fcntl.ioctl(b, 0x40049409, a.fileno())      # FICLONE
    except OSError:
        shutil.copyfile(src, dst)           # another kind of drive


def raw_backup(game, paths, kind="manual"):
    """Copy the save paths into a new dated backup. When a backup already holds
    the very same files, keep that one: the result says "unchanged". A path with
    no files doesn't stop the others: "skipped" lists (path, why), and "missing"
    says how many of the picked paths had nothing. fileCount 0 means there was nothing to back up."""
    from .backup_engine import _lock_for
    with _lock_for(game):
        return _raw_backup(game, paths, kind)


def _raw_backup(game, paths, kind, keep=None):
    """raw_backup with the game's lock held. keep: a backup not to drop."""
    import datetime
    import json
    import tempfile
    if not (game.get("backup_key") or game.get("id")):
        raise ValueError("Save the library entry before backing up.")
    root = raw_root(game)
    parent = root / raw_name(game)
    if any(p.is_symlink() for p in (root, parent, root.parent / "raw")):
        raise ValueError("Unsafe backup folder.")
    own = root.parent.resolve()
    files, links, skipped, origins = {}, [], [], {}
    for path in _save_paths(paths):
        src = path.resolve()            # a picked link means what it points to
        if own.is_relative_to(src) or src.is_relative_to(own):
            raise ValueError("Save paths must be separate from the backup folder.")
        before = len(links)
        found = {path.name / item.relative_to(src): item
                 for item in _files(src, links)} if src.exists() else {}
        if found:
            files.update(found)
            origins[path.name] = path
        else:
            skipped.append((path, "not there" if not src.exists() else
                            "empty" if len(links) == before else
                            "only holds links. Add the folder they point to instead: "
                            f"{links[before].resolve()}"))
    missing = len(skipped)
    skipped += [(p, "link" if p.is_symlink() else "not a file") for p in links]
    for path, why in skipped:
        _NAGOLog.session(f"[backups] not backed up: {path}: {why}")
    _raw_adopt(game)
    for old in _real_dirs(root):
        if old.name.startswith(".new-"):
            shutil.rmtree(old, ignore_errors=True)  # half a copy, cut off by a crash
    result = dict(fileCount=len(files), skipped=skipped, missing=missing,
                  totalBytes=sum(f.stat().st_size for f in files.values()))
    if not files:
        return result
    versions = [v for v in _raw_list(game) if not v.get("read_only")]
    for v in versions:
        if _raw_same(files, _version_path(v), origins):
            return dict(result, unchanged=True, dest=str(_version_path(v)),
                        stamp=_fmt_stamp_short(v["when"]))
    parent.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    last = _version_path(versions[0]) if versions else None
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as tmp:
        stage = Path(tmp) / "snapshot"
        for rel, item in files.items():
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            # Most of a save folder is the same as last time.
            if last and _same_file(item, last / rel):
                _copy_shared(last / rel, target)
                shutil.copystat(item, target)
            else:
                shutil.copy2(item, target)
        (stage / _ORIGINS).write_text(
            json.dumps({name: str(p) for name, p in origins.items()}, indent=1))
        dest = _raw_folder(parent, now, kind)
        stage.rename(dest)
    limit = _RAW_LIMIT_BEFORE if kind == "before" else _RAW_LIMIT
    same_kind = [v for v in _raw_list(game) if v["kind"] == kind and not v.get("read_only")]
    for v in same_kind[limit:]:
        if _version_path(v) != keep:
            shutil.rmtree(_version_path(v), ignore_errors=True)
    return dict(result, dest=str(dest), stamp=_fmt_stamp_short(now))


def raw_approval(source, paths):
    """Bind the confirmation to the snapshot and the chosen live locations."""
    def stamp(p):
        try:
            st = p.stat()
        except FileNotFoundError:
            return None
        return p.resolve(), st.st_dev, st.st_ino, st.st_ctime_ns
    return stamp(source), [stamp(p) for p in _save_paths(paths)]


def raw_restore(game, paths, approved=None, source=None):
    """source: the backup folder picked, else the newest one. The saves it
    replaces are backed up first."""
    from .backup_engine import _lock_for
    from .save_safety import atomic_copy, rollback_files
    from .prefix import prefix_location_error
    from .saves import save_prefix
    with _lock_for(game):
        source = source or raw_source(game)
        if source is None:
            raise ValueError("No backup found.")
        if approved is not None and raw_approval(source, paths) != approved:
            raise ValueError("The backup changed. Review it again.")
        if source.parent == NAGO_MANUAL_BACKUPS and approved is None:
            raise ValueError("Confirm the legacy backup first.")
        # Explicit paths outside Wine remain usable with the prefix drive offline.
        base = save_prefix(game)
        if game.get("game_type") in ("proton", "gog") and game.get("id") and not base:
            raise ValueError("Cannot verify the Wine prefix for this game.")
        plan = raw_plan(source, paths)
        for dst in (place["path"].resolve() for place in plan["places"]):
            if base and dst.is_relative_to(base.resolve()):
                error = prefix_location_error(base)
                if error:
                    raise ValueError(error)
            if dst.is_relative_to(source.resolve()) or source.resolve().is_relative_to(dst):
                raise ValueError("Restore destination overlaps the backup.")
        try:
            _raw_backup(game, paths, "before", keep=source)
        except (OSError, ValueError) as exc:
            raise ValueError("Nothing was restored. Your current saves couldn't be "
                             f"backed up first:\n{exc}") from exc
        copies = plan["copies"]
        with rollback_files([target for _, target in copies]):
            for item, target in copies:
                atomic_copy(item, target)
        return {"restored": len(copies)}


class ManualBackupWorker(_NAGOThread):
    writes_saves = True
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, game, paths, kind="manual"):
        super().__init__()
        self._game, self._paths, self._kind = game, paths, kind

    def run(self):
        try:
            self.done.emit(raw_backup(self._game, self._paths, self._kind))
        except Exception as exc:
            self.failed.emit(str(exc))


class ManualRestoreWorker(ManualBackupWorker):
    def __init__(self, game, paths, approved=None, source=None):
        super().__init__(game, paths)
        self._approved, self._source = approved, source

    def run(self):
        try:
            self.done.emit(raw_restore(self._game, self._paths, self._approved, self._source))
        except Exception as exc:
            self.failed.emit(str(exc))


# ── Save locations list (Save backups tab) ────────────────────────────────────
# Where this game's saves are: Ludusavi's own backup preview (exactly what Back
# up would grab) or the manual paths. One row per folder, files underneath.
# Cached per game across dialog opens; the key folds in everything that can
# change the answer, so playing the game, a backup or new paths rescan on their
# own — no timer, no watcher.
_SAVE_LIST_CACHE: dict = {}       # game id -> (key, rows)
_SAVE_LIST_CHILD_CAP = 200        # files listed under one folder before "… N more"


def _save_size(n: int) -> str:
    """_human_size, but a file under 1 KB reads "120 B" rather than "0 KB"."""
    return f"{int(n)} B" if int(n) < 1024 else _human_size(int(n))


def _newest_mtime(paths) -> float:
    """When the newest of these files last changed (0 if none can be read).
    Part of each row, so a save rewritten at the same size still counts as
    a change when the list is refreshed."""
    best = 0.0
    for p in paths:
        try:
            best = max(best, os.stat(p).st_mtime)
        except OSError:
            pass
    return best


def _save_list_group(files) -> list:
    """[(path, bytes)] -> one row per folder holding them."""
    groups: dict = {}
    for path, size in files:
        d, name = os.path.split(str(path))
        g = groups.setdefault(d, {"dir": d, "kind": "dir", "files": [], "count": 0, "size": 0})
        g["count"] += 1
        g["size"] += int(size or 0)
        g["files"].append((name, int(size or 0)))
    for g in groups.values():
        g["mtime"] = _newest_mtime(os.path.join(g["dir"], n) for n, _s in g["files"])
    rows = sorted(groups.values(), key=lambda g: g["dir"].lower())
    for g in rows:
        g["files"].sort(key=lambda f: f[0].lower())
    return rows


def _save_list_scan_manual(paths) -> list:
    """The paths picked under Save paths: a folder lists every file inside it
    (what the copy backup takes), a file stands alone, a gone path says so."""
    rows = []
    for raw in paths:
        p = Path(str(raw)).expanduser()
        if p.is_dir():
            files = []
            for root, _dirs, names in os.walk(p):
                for n in names:
                    fp = os.path.join(root, n)
                    if os.path.islink(fp):
                        continue            # not backed up either
                    try:
                        sz = os.path.getsize(fp)
                    except OSError:
                        sz = 0
                    files.append((os.path.relpath(fp, p), sz))
            files.sort(key=lambda f: f[0].lower())
            rows.append({"dir": str(p), "kind": "dir", "files": files,
                         "count": len(files), "size": sum(sz for _n, sz in files),
                         "mtime": _newest_mtime(os.path.join(p, n) for n, _s in files)})
        elif p.is_file():
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            rows.append({"dir": str(p), "kind": "file", "files": [], "count": 1, "size": sz,
                         "mtime": _newest_mtime([p])})
        else:
            rows.append({"dir": str(p), "kind": "missing", "files": [], "count": 0, "size": 0})
    return rows


def _save_path_display(path: str, install_dir: str = "") -> str:
    """Short form for the list: inside a Wine prefix → "Prefix › Documents/…"
    (the drive_c/users/<name>/ part dropped), inside the game folder →
    "Game folder › …", under home → "~/…". Full path stays in the menu."""
    s = str(path)
    if install_dir:
        base = str(install_dir).rstrip("/")
        if s == base:
            return "Game folder"
        if s.startswith(base + "/"):
            return "Game folder › " + s[len(base) + 1:]
    i = s.find("/drive_c/")
    if i != -1:
        rel = s[i + len("/drive_c/"):]
        if rel.startswith("users/"):
            parts = rel.split("/", 2)
            rel = parts[2] if len(parts) > 2 else ""
        return "Prefix › " + rel if rel else "Prefix"
    return _home_short(s)


def _save_tip(path: str, install_dir: str = "", holds: str = "", missing: bool = False) -> str:
    """A save-list row's tooltip: just where it is, as breadcrumbs ending in
    the item itself (Prefix › Documents › … › Profiles › 5163396A) — no
    home / prefix / drive_c noise. Size and date are on the row already;
    open folder / copy full path are under right-click. holds is unused,
    kept so callers needn't change."""
    p = str(path).rstrip("/")
    crumbs = _save_path_display(p, install_dir)
    # Lines break only after a "›": no-break spaces inside each folder name.
    crumbs = "\u00a0› ".join(x.replace(" ", "\u00a0")
                              for x in crumbs.replace(" › ", "/").split("/") if x)
    return crumbs + ("\n\nMissing: it isn't there any more" if missing else "")


class SaveListWorker(_NAGOThread):
    """Builds the custom-paths save list off the UI thread by walking the
    picked paths. (Ludusavi mode lists through backup_engine.preview.)"""
    done   = pyqtSignal(object)    # list of rows (see _save_list_group)
    failed = pyqtSignal(str)

    def __init__(self, game: dict, manual=None, parent=None):
        super().__init__(parent)
        self._game = dict(game)
        self._manual = list(manual or [])

    def run(self):
        try:
            self.done.emit(_save_list_scan_manual(self._manual))
        except Exception as e:
            _NAGOLog.session(f"[savelist] {e}")
            self.failed.emit(str(e))


# File-type icons for the save list: (icon, dark colour, light colour).
_FT_SAVE = ("floppy-disk", "#60a5fa", "#2563eb")
_FT_CONFIG = ("gear-six", "#a78bfa", "#7c3aed")
_FT_TEXT = ("file-text", "#d4d4d8", "#52525b")
_FT_IMAGE = ("file-image", "#4ade80", "#16a34a")
_FT_ARCHIVE = ("file-zip", "#fbbf24", "#d97706")
_FT_OTHER = ("file", "#71717a", "#a1a1aa")
_FT_BY_EXT = {}
for _ft, _exts in ((_FT_SAVE, "sav save sav1 sav2 dat bin sl2 es3 rpgsave rvdata2 rxdata "
                              "profile slot gam svg0 sv sve"),
                   (_FT_CONFIG, "ini cfg conf config json xml yaml yml toml vdf plist reg"),
                   (_FT_TEXT, "txt log md csv"),
                   (_FT_IMAGE, "png jpg jpeg bmp webp tga dds gif"),
                   (_FT_ARCHIVE, "zip 7z gz rar tar bz2 xz")):
    for _e in _exts.split():
        _FT_BY_EXT[_e] = _ft


def _file_type_icon(name: str) -> tuple:
    """(icon, dark colour, light colour) for a file in the save list, by its
    extension; a plain grey page for anything unknown (or without one)."""
    base = os.path.basename(name)
    ext = base.rsplit(".", 1)[1].lower() if "." in base.strip(".") else ""
    return _FT_BY_EXT.get(ext, _FT_OTHER)


class _SaveListDelegate(QStyledItemDelegate):
    """Paints the save list: caret + short path on folder rows, file names
    indented under them, muted sizes on the right, faint grid lines between
    rows and before the size column."""
    ROW_H = 28

    def __init__(self, view):
        super().__init__(view)
        self._view = view

    def sizeHint(self, opt, idx):
        return QSize(opt.rect.width(), self.ROW_H)

    def paint(self, p, opt, idx):
        p.save()
        r = opt.rect
        data = idx.data(Qt.ItemDataRole.UserRole) or {}
        child = idx.parent().isValid()
        if opt.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(r, QColor(_t("#303038", "#e7edf7")))
        line = QPen(QColor(_t("#323239", "#dcdce4")))
        line.setCosmetic(True)          # one screen pixel at any scale (see _HairLine)
        line.setWidth(0)
        p.setPen(line)
        p.drawLine(r.left(), r.bottom(), r.right(), r.bottom())
        f = QFont(opt.font)
        f.setPixelSize(13)
        p.setFont(f)
        fm = QFontMetrics(f)
        # File names and sizes: a step under the folder rows' text, but not
        # faded (#7a7a84 read as disabled on the dark card).
        muted = QColor(_t("#a1a1aa", "#52525b"))
        if idx.column() == 1:
            p.drawLine(r.left(), r.top(), r.left(), r.bottom())
            p.setPen(muted)
            p.drawText(r.adjusted(10, 0, -10, 0),
                       int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                       idx.data(Qt.ItemDataRole.DisplayRole) or "")
            p.restore()
            return
        x = r.left() + 10
        if not child and data.get("kind") == "dir" and data.get("count"):
            name = "caret-down" if self._view.isExpanded(idx) else "caret-right"
            ph_icon(name, 12, muted.name()).paint(p, QRect(x, r.center().y() - 6, 12, 12))
        x = r.left() + (52 if child else 30)
        kind = data.get("kind")
        if child and kind == "file":
            icon, dark, light = _file_type_icon(data.get("path") or "")
            ph_icon(icon, 14, _t(dark, light)).paint(p, QRect(x, r.center().y() - 7, 14, 14))
            x += 20
        elif not child and kind in ("dir", "file", "missing"):
            if kind == "file":          # a single file picked under Save paths
                icon, dark, light = _file_type_icon(data.get("path") or "")
            else:
                icon = "folder-open" if kind == "dir" and self._view.isExpanded(idx) else "folder"
                dark, light = ("#facc15", "#ca8a04") if kind == "dir" else ("#71717a", "#a1a1aa")
            ph_icon(icon, 16, _t(dark, light)).paint(p, QRect(x, r.center().y() - 8, 16, 16))
            x += 22
        if child or data.get("kind") in ("missing", "more"):
            p.setPen(muted)
        else:
            p.setPen(QColor(_t("#e4e4e7", "#27272a")))
        text = idx.data(Qt.ItemDataRole.DisplayRole) or ""
        room = max(0, r.right() - 8 - x)
        p.drawText(QRect(x, r.top(), room, r.height()),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   fm.elidedText(text, Qt.TextElideMode.ElideMiddle, room))
        p.restore()


class _WholeRowsBox(QWidget):
    """Holds the save list at a height of whole rows: the room it's given,
    rounded down to a multiple of the row height (plus the list's 1 px
    border), top-aligned — so the last row is never cut in half."""
    def __init__(self, view, row_h: int, parent=None):
        super().__init__(parent)
        self._view = view
        self._row_h = row_h
        view.setParent(self)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def sizeHint(self):
        return self._view.sizeHint()

    def minimumSizeHint(self):
        return QSize(0, self._row_h + 2 * self._view.frameWidth())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        frame = 2 * self._view.frameWidth()
        rows = max(1, (self.height() - frame) // self._row_h)
        self._view.setGeometry(0, 0, self.width(), rows * self._row_h + frame)


class SaveListView(QTreeWidget):
    """The list itself. Left click opens/closes a folder; right click gives
    Open folder / Copy path / Refresh, in NAGO's menu style."""
    refresh_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("saveList")
        self.setColumnCount(2)
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setIndentation(0)
        self.setUniformRowHeights(True)
        self.setExpandsOnDoubleClick(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setItemDelegate(_SaveListDelegate(self))
        # Scrolls a whole row at a time, so the top row is never cut.
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.itemClicked.connect(self._toggle)
        self.restyle()

    def restyle(self):
        self.setStyleSheet(
            f"QTreeWidget#saveList {{ background: {_t('#19191d', '#ffffff')}; "
            f"border: 1px solid {_t('#42424b', '#c4c4cf')}; border-radius: 8px; }}"
            "QTreeWidget#saveList::item { border: none; background: transparent; }")

    def set_rows(self, rows: list, install_dir: str = ""):
        self.clear()
        widest = 0
        fm = QFontMetrics(self.font())
        for g in rows:
            if g["kind"] == "missing":
                size = "Missing"
            elif g["kind"] == "file":
                size = _save_size(g["size"])
            else:
                n = g["count"]
                size = f"{n} file{'' if n == 1 else 's'} · {_save_size(g['size'])}"
            top = QTreeWidgetItem([_save_path_display(g["dir"], install_dir), size])
            top.setData(0, Qt.ItemDataRole.UserRole, {"kind": g["kind"], "path": g["dir"],
                                                      "count": len(g["files"])})
            top.setToolTip(0, _save_tip(g["dir"], install_dir,
                                        size if g["kind"] == "dir" else "",
                                        g["kind"] == "missing"))
            widest = max(widest, fm.horizontalAdvance(size))
            files = g["files"]
            for name, sz in files[:_SAVE_LIST_CHILD_CAP]:
                c = QTreeWidgetItem([name, _save_size(sz)])
                c.setData(0, Qt.ItemDataRole.UserRole,
                          {"kind": "file", "path": os.path.join(g["dir"], name)})
                c.setToolTip(0, _save_tip(os.path.join(g["dir"], name), install_dir))
                top.addChild(c)
            if len(files) > _SAVE_LIST_CHILD_CAP:
                more = QTreeWidgetItem([f"… and {len(files) - _SAVE_LIST_CHILD_CAP} more", ""])
                more.setData(0, Qt.ItemDataRole.UserRole, {"kind": "more", "path": g["dir"]})
                top.addChild(more)
            self.addTopLevelItem(top)
        self.setColumnWidth(1, widest + 20 + 8)

    def _toggle(self, item, _col):
        if item.parent() is None and item.childCount():
            item.setExpanded(not item.isExpanded())

    def _menu(self, pos):
        item = self.itemAt(pos)
        data = (item.data(0, Qt.ItemDataRole.UserRole) or {}) if item else {}
        path = data.get("path") or ""
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        open_act = copy_act = None
        if path:
            folder = path if data.get("kind") in ("dir", "more") else os.path.dirname(path)
            open_act, _ = _make_menu_row(menu, "folder-open", "Open folder",
                                         disabled=not os.path.isdir(folder))
            menu.addAction(open_act)
            copy_act, _ = _make_menu_row(menu, "copy", "Copy path")
            menu.addAction(copy_act)
            menu.addSeparator()
        ref_act, _ = _make_menu_row(menu, "arrows-clockwise", "Refresh list")
        menu.addAction(ref_act)
        act = menu.exec(self.viewport().mapToGlobal(pos))
        if act is None:
            return
        if act == open_act and os.path.isdir(folder):
            subprocess.Popen(["xdg-open", folder])
        elif act == copy_act:
            QApplication.clipboard().setText(path)
        elif act == ref_act:
            self.refresh_requested.emit()


def _windows_user_dir(game: dict) -> "Path | None":
    """The Windows user folder in the game's prefix, where most games save."""
    from .saves import resolve_steam_prefix, wine_save_root
    try:
        base = (resolve_steam_prefix((game.get("exe_path") or "").strip())
                if game.get("game_type") == "steam" else wine_save_root(game))
        users = [p for p in (base / "drive_c/users").iterdir()
                 if p.is_dir() and not p.is_symlink() and p.name != "Public"] if base else []
    except OSError:
        return None
    # Proton's own user first; a plain Wine prefix has the Linux user's name.
    return min(users, key=lambda p: (p.name != "steamuser", p.name), default=None)


class ManualPathsDialog(_ResizableDialog):
    """Select files/folders to back up manually for games ludusavi can't find."""

    def __init__(self, game: dict, paths: list, parent=None,
                 ok_label: str = "Back up now"):
        super().__init__(parent)
        self.setWindowTitle("Select save paths")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        _min_w = 540 + self._SHADOW * 2
        _min_h = 360 + self._SHADOW * 2
        self.setMinimumSize(_min_w, _min_h)
        self._paths = list(paths)
        self._game  = game
        self._start = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        layout = QVBoxLayout(root)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 18, 20, 16)

        title = QLabel("Select save paths")
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        lbl = QLabel(
            f"Select the files or folders that contain saves for "
            f"<b>{game.get('name','')}</b>.<br>"
            "These will be used for all future backups automatically."
        )
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        self._list = QListWidget()
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        for p in self._paths:
            self._list.addItem(p)
        layout.addWidget(self._list)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_folder = QPushButton("  Add folder…")
        add_folder.setIcon(ph_icon("folder-plus", 18))
        add_folder.setIconSize(QSize(18, 18))
        add_folder.setObjectName("secondary")
        add_folder.clicked.connect(self._add_folder)
        add_file = QPushButton("  Add file…")
        add_file.setIcon(ph_icon("file-plus", 18))
        add_file.setIconSize(QSize(18, 18))
        add_file.setObjectName("secondary")
        add_file.clicked.connect(self._add_file)
        self._remove_btn = QPushButton("  Remove")
        self._remove_btn.setIcon(ph_icon("trash", 18))
        self._remove_btn.setIconSize(QSize(18, 18))
        self._remove_btn.setObjectName("secondary")
        self._remove_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(add_folder)
        btn_row.addWidget(add_file)
        btn_row.addStretch()
        btn_row.addWidget(self._remove_btn)
        layout.addLayout(btn_row)

        dlg_btns = QHBoxLayout()
        dlg_btns.setSpacing(8)
        cancel = QPushButton("  Cancel")
        cancel.setIcon(ph_icon("x", 18))
        cancel.setIconSize(QSize(18, 18))
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        ok = QPushButton(f"  {ok_label}")
        ok.setIcon(ph_icon("floppy-disk", 18, ON_ACCENT))
        ok.setIconSize(QSize(18, 18))
        ok.setObjectName("primary")
        ok.clicked.connect(self.accept)
        dlg_btns.addStretch()
        dlg_btns.addWidget(cancel)
        dlg_btns.addWidget(ok)
        layout.addLayout(dlg_btns)

        self._setup_resize("manual_paths_dialog", _min_w, 480 + self._SHADOW * 2)

    def _browse_start(self) -> str:
        if self._start:
            return self._start
        user = _windows_user_dir(self._game)
        if user:
            return str(user)
        inst = (self._game.get("install_dir") or "").strip()
        if inst:
            return inst
        exe = (self._game.get("exe_path") or "").strip()
        return str(Path(exe).parent) if exe else str(Path.home())

    def _add_folder(self):
        picked = QFileDialog.getExistingDirectory(
            self, "Choose a save folder", self._browse_start()
        )
        if not picked:
            return
        self._start = picked
        if picked not in self._paths and not self._name_clash(picked):
            self._paths.append(picked)
            self._list.addItem(picked)

    def _add_file(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Choose save files", self._browse_start()
        )
        for f in files:
            if f not in self._paths and not self._name_clash(f):
                self._paths.append(f)
                self._list.addItem(f)
        if files:
            self._start = str(Path(files[0]).parent)

    def _name_clash(self, path: str) -> bool:
        """True (after telling the user) when `path` ends in the same name as
        an entry already listed — the backup stores each path under that name,
        so the two would overwrite each other."""
        name = Path(path).name
        other = next((p for p in self._paths if Path(p).name == name), "")
        if not other:
            return False
        NAGOMessageBox.warning(
            self, "Same Name",
            f'"{name}" is already in the list:\n{other}\n\n'
            "Two entries with the same name would overwrite each other in "
            "the backup. Pick their parent folder instead."
        )
        return True

    def _remove_selected(self):
        row = self._list.currentRow()
        if row < 0:
            return
        self._list.takeItem(row)
        self._paths.pop(row)

    def result_paths(self) -> list:
        return list(self._paths)
