"""Settings dialog, History page and Logs page."""

import threading
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QCursor, QFont, QImage, QPainter, QPainterPath
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QScrollArea,
    QSizePolicy, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from .config import clean_sgdb_key, get_setting
from .common import ART_PATH, _home_short, _human_size
from .logs import _NAGOLog
from . import terminal_capture
from .db import db_con, format_playtime
from .theme import _t
from .icons import ph_icon
from .widgets_base import _ElideLabel, _NAGODialog, NAGOMessageBox
from .menus import _make_menu_row, _menu_stylesheet, _MenuHoverSync
from .removal import (
    _dir_size, _hist_date, _history_cat_pairs, _resolve_history_cats,
    _identity, _wipe_paths, _game_backup_dirs, history_rows,
)
from .widgets import _tight_btn, _v2_segbar, _v2_segbar_restyle
from .settings_page import SettingsPage


class SettingsDialog(_NAGODialog):
    """Settings in the Edit/Add frame: section bar, one card, Cancel / Save.

    Hosts the single SettingsPage the main window owns — its install workers
    must outlive any one dialog — so the page is borrowed on open and handed
    back by MainWindow._show_settings after exec() returns. Cancel, Esc and
    the close path all go through reject(), which reverts the page (that also
    undoes the live accent preview)."""
    W = 620
    H = 664

    def __init__(self, page: "SettingsPage", parent=None):
        super().__init__(parent)
        self._page = page
        self.setWindowTitle("Settings")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        S = self._SHADOW
        self.setFixedWidth(self.W + S * 2)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(S, S, S, S)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(20, 16, 20, 20)
        lay.setSpacing(12)
        title = QLabel("Settings")
        title.setObjectName("dlgTitle")
        lay.addWidget(title)
        lay.addWidget(page, 1)
        page.show()
        # No Enter-to-click: in a QDialog every push button is autoDefault, so
        # Enter in any field re-fires whichever button last had focus
        # (Browse…, Install, Sign out…). Fields here have no "submit" meaning
        # except the GOG code box, which handles returnPressed itself.
        for _b in root.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)
        page.v2_cancel_btn.clicked.connect(self.reject)
        page.v2_save_btn.clicked.connect(self._on_save)
        h = self.H + S * 2
        scr = (parent.window().screen() if parent is not None and parent.window() else None) \
            or QApplication.primaryScreen()
        if scr is not None:
            h = min(h, scr.availableGeometry().height() - 48)
        self.setFixedHeight(h)

    def showEvent(self, e):
        super().showEvent(e)
        if getattr(self, "_fitted", False):
            return
        self._fitted = True
        self._fit_to_tabs()
        # Second pass once the window system has settled the real geometry
        # (fractional scaling can shift it after the first show).
        QTimer.singleShot(0, self._fit_to_tabs)

    def _fit_to_tabs(self):
        """Make the pane exactly as tall as Wine & Proton needs, with the env
        list holding as many whole rows as that height allows (at least
        ENV_ROWS_VISIBLE), and never shorter than any other tab.

        Rows are rounded UP to cover the space the dialog already has, so
        Wine & Proton always ends flush under Add variable — the dialog grows
        by under one row rather than leaving a gap. Shorter tabs keep their
        slack at the bottom, as they always have."""
        page = self._page
        try:
            pitch = page.v2_fit_env()            # resets to the minimum rows
            if pitch <= 0:
                return
            have = page._v2_stack.height()
            wine_sa = page._v2_pages["wine"]
            wine_min = wine_sa.widget().sizeHint().height()
            other = max(sa.widget().sizeHint().height()
                        for k, sa in page._v2_pages.items() if k != "wine")
            chrome = self.height() - have
            scr = self.screen() or QApplication.primaryScreen()
            max_pane = ((scr.availableGeometry().height() - 48 - chrome)
                        if scr is not None else 10 ** 6)
            target = min(max(have, other, wine_min), max_pane)
            extra = -(-(target - wine_min) // pitch)          # ceil
            if wine_min + extra * pitch > max_pane:           # screen-bound:
                extra = (max_pane - wine_min) // pitch        # whole rows that fit
            rows = min(12, page.ENV_ROWS_VISIBLE + max(0, extra))
            page.v2_fit_env(rows)
            pane = min(max(other, wine_sa.widget().sizeHint().height()), max_pane)
            if pane != have:
                self.setFixedHeight(chrome + pane)
        except (RuntimeError, KeyError, ValueError):
            pass

    def _on_save(self):
        self._page._save()
        if getattr(self._page, "_last_save_ok", False):
            self.accept()

    def reject(self):
        try:
            self._page.revert()
        except RuntimeError:
            pass
        super().reject()

    def done(self, r):
        # The page outlives this dialog: drop our connections so the next
        # dialog's buttons don't also fire into this one.
        for sig, slot in ((self._page.v2_cancel_btn.clicked, self.reject),
                          (self._page.v2_save_btn.clicked, self._on_save)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        super().done(r)


_HIST_TYPE = {"steam": "Steam", "gog": "GOG", "proton": "Proton", "native": "Native"}
# (key, header, width; 0 = stretch). Sized so the list fits NAGO's smallest
# window (1010 px wide, 180 px sidebar) with room left for where it lived.
_HIST_COLS = (("name", "Name", 0), ("last", "Last session", 108),
              ("total", "Total", 88), ("played", "Last played", 112),
              ("moved", "Moved", 100))
_HIST_ACT_W = 120
_HIST_ROW_H = 48
_HIST_GAP = 12


class _NameLabel(_ElideLabel):
    """An _ElideLabel that asks for its full text width: it takes the room it
    needs and only ends in … when the row is too narrow."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

    def sizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance(self._full) + 2,
                     super().sizeHint().height())


class _HistIcon(QWidget):
    """The History row's icon: the chosen one, rounded, or the name's first
    letter on a neutral square when there's none."""
    S = 28

    def __init__(self, path: str, name: str, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.S, self.S)
        self._img = QImage(path) if path and Path(path).is_file() else QImage()
        ch = next((c for c in (name or "") if c.isalnum()), "?")
        self._letter = ch.upper()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = QRectF(0, 0, self.S, self.S)
        path = QPainterPath()
        path.addRoundedRect(r, 6, 6)
        if not self._img.isNull():
            p.setClipPath(path)
            p.drawImage(r, self._img)
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(_t("#2a2a30", "#e2e2e8")))
            p.drawPath(path)
            f = QFont(self.font())
            f.setPixelSize(13)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor(_t("#a1a1aa", "#52525b")))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, self._letter)
        p.end()


class _HistRow(QWidget):
    """One History entry: icon and name. Right-click for Restore / Remove
    from History. Resting on the row for a second shows the rest (playtime,
    dates, where it lived) in a tooltip; hover itself only shades the row."""

    def __init__(self, row: dict, page: "HistoryPage"):
        super().__init__()
        self.row = row
        self._page = page
        self._hover = False
        self.setFixedHeight(_HIST_ROW_H)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 0, 8, 0)
        h.setSpacing(16)
        self._icon = _HistIcon(row.get("icon_path") or "", row.get("name") or "")
        h.addWidget(self._icon)
        h.addSpacing(-4)          # icon sits a little closer to its name
        nm = _NameLabel(row.get("name") or "")
        nm.setObjectName("histName")
        nm.setStyleSheet("font-size: 14px; font-weight: 600; background: transparent;")
        h.addWidget(nm, 1)
        # Details live in a tooltip after a short rest on the row (_TIP_MS),
        # not on hover, so sweeping the mouse down the list changes nothing.
        self._tip_html = self._details_html(row, page)
        self._tip_timer = QTimer(self)
        self._tip_timer.setSingleShot(True)
        self._tip_timer.setInterval(self._TIP_MS)
        self._tip_timer.timeout.connect(self._show_tip)
        self._tip_blocked = False
        # No buttons: Restore and Remove from History are on the right-click
        # menu (contextMenuEvent).

    _TIP_MS = 1000

    @staticmethod
    def _details_html(row: dict, page) -> str:
        """Name as a heading, then dimmed labels and their values in two
        tidy columns. Paths may break after any '/' so they never overflow."""
        import html as _h
        dim = _t("#a1a1aa", "#71717a")
        gt = row.get("game_type") or ""
        if gt == "steam":
            where = f"AppID {row.get('store_key') or row.get('exe_path') or '?'}"
        else:
            where = _home_short(row.get("install_dir") or row.get("exe_path") or "")
        items = [
            ("Played", format_playtime(row.get("playtime_minutes") or 0) or "Never"),
            ("Last session", format_playtime(row.get("last_session_minutes") or 0) or "—"),
            ("Last played", _hist_date(row.get("last_played")) or "—"),
            ("Score", f"★ {float(row.get('rating') or 0):g}" if float(row.get("rating") or 0) else "—"),
            ("Categories", HistoryPage._cat_names(row) or "—"),
            ("Type", _HIST_TYPE.get(gt, gt.title()) or "—"),
            ("Steam" if gt == "steam" else "Location", where or "—"),
            ("Moved", _hist_date(row.get("moved_at")) or "—"),
        ]
        line = _t("#3f3f46", "#d4d4d8")
        cells = []
        for i, (k, v) in enumerate(items):
            # Room under the title; a hairline before "Score" splits the play
            # stats from the rest.
            top = 10 if i == 0 else 7 if k == "Score" else 2
            bot = 7 if k == "Last played" else 2
            rule = f" border-top:1px solid {line};" if k == "Score" else ""
            cells.append(
                f"<tr><td style='color:{dim}; padding:{top}px 16px {bot}px 0;"
                f" white-space:nowrap;{rule}'>{_h.escape(k)}</td>"
                f"<td width='100%' style='padding:{top}px 0 {bot}px 0;{rule}'>"
                f"{_h.escape(v).replace('/', '/&#8203;')}</td></tr>")
        return (f"<div style='font-weight:600;'>{_h.escape(row.get('name') or '')}</div>"
                f"<table cellspacing='0' cellpadding='0' width='100%'>{''.join(cells)}</table>")

    def _show_tip(self):
        """After the rest: show NAGO's own tooltip, unless the pointer has
        left or the row was clicked (a right-click menu must not get a
        tooltip on top of it)."""
        if not self._hover or self._tip_blocked:
            return
        lp = self.mapFromGlobal(QCursor.pos())
        if not self.rect().contains(lp) or isinstance(self.childAt(lp), QPushButton):
            return
        from PyQt6.QtGui import QHelpEvent
        self.setToolTip(self._tip_html)
        QApplication.sendEvent(self, QHelpEvent(QEvent.Type.ToolTip, lp, QCursor.pos()))

    def event(self, e):
        t = e.type()
        if t == QEvent.Type.HoverEnter:
            self._hover = True
            self._tip_blocked = False
            self._tip_timer.start()
            self.update()
        elif t == QEvent.Type.HoverLeave:
            self._hover = False
            self._tip_blocked = False
            self._tip_timer.stop()
            self.setToolTip("")
            self.update()
        elif t in (QEvent.Type.MouseButtonPress, QEvent.Type.ContextMenu):
            # Any click ends the tooltip for this visit to the row.
            self._tip_blocked = True
            self._tip_timer.stop()
            self.setToolTip("")
        elif t == QEvent.Type.ToolTip and not self.toolTip():
            return True       # nothing before the rest is up
        return super().event(e)

    def paintEvent(self, e):
        p = QPainter(self)
        if self._hover:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(_t("#1f1f24", "#ececf1")))
            p.drawRoundedRect(QRectF(self.rect()), 8, 8)
        elif not getattr(self, "_last", False):
            # Row divider: one pixel, a shade off the page background, inset
            # to the row's text edges. None under the last row.
            p.setPen(QColor(_t("#2f2f35", "#d6d6dc")))
            y = self.height() - 1
            p.drawLine(12, y, self.width() - 8, y)
        p.end()

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags()
                            | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        _MenuHoverSync(menu)
        ra, _ = _make_menu_row(menu, "arrows-counter-clockwise", "Restore")
        menu.addAction(ra)
        ia, _ = _make_menu_row(menu, "image", "Change icon\u2026")
        menu.addAction(ia)
        menu.addSeparator()
        xa, _ = _make_menu_row(menu, "trash", "Remove from History")
        menu.addAction(xa)
        a = menu.exec(e.globalPos())
        if a == ra:
            self._page.restore_requested.emit(int(self.row["id"]))
        elif a == ia:
            self._page._change_icon(self.row)
        elif a == xa:
            self._page._remove(int(self.row["id"]))


class HistoryPage(QWidget):
    """Games you're done with: name, playtime and where they lived. Restore
    puts one back in the Library; Remove from History forgets it."""

    restore_requested = pyqtSignal(int)
    prefixes_changed = pyqtSignal()
    view_count = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []
        self._filter = ""
        self._sort = ("moved", True)         # newest moves first
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QWidget()
        head.setObjectName("transparentBg")
        hh = QHBoxLayout(head)
        hh.setContentsMargins(24 + 12, 16, 24 + 8, 6)
        self._hh = hh
        hh.setSpacing(_HIST_GAP)
        # Button area sized from Restore's own text, so it never clips at
        # any font or scale; the header reserves the same width.
        _probe = QPushButton("  Restore")
        _probe.setObjectName("secondary")
        _probe.setIcon(ph_icon("arrows-counter-clockwise", 16))
        _probe.ensurePolished()
        self._act_w = max(_HIST_ACT_W, _probe.sizeHint().width() + 6 + 32)
        _probe.deleteLater()
        self._heads = {}
        for key, text, w in _HIST_COLS:
            b = QPushButton(text.upper())
            b.setObjectName("histHead")
            b.setFlat(True)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            b.clicked.connect(lambda _=False, k=key: self._sort_by(k))
            if w:
                b.setFixedWidth(w)
                hh.addWidget(b)
            else:
                b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                hh.addWidget(b, 1)
            self._heads[key] = b
        sp = QWidget()
        sp.setFixedWidth(self._act_w)
        hh.addWidget(sp)
        outer.addWidget(head)
        # Column headers retired: rows show the name, details on hover.
        # Kept built (and sortable from code) but not shown.
        head.hide()
        self.scroll = QScrollArea()
        self.scroll.setObjectName("libraryScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setObjectName("libraryViewport")
        self._body = QWidget()
        self._body.setObjectName("libraryGrid")
        self._lay = QVBoxLayout(self._body)
        self._lay.setContentsMargins(24, 16, 24, 24)
        self._lay.setSpacing(0)
        self.scroll.setWidget(self._body)
        outer.addWidget(self.scroll, 1)
        # Headers stay over their columns when the scrollbar takes width.
        self.scroll.verticalScrollBar().rangeChanged.connect(
            lambda *_: QTimer.singleShot(0, self._sync_head_margin))
        self._empty = QWidget()
        ev = QVBoxLayout(self._empty)
        ev.setContentsMargins(0, 80, 0, 0)
        ev.setSpacing(6)
        e1 = QLabel("History is empty")
        e1.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        e1.setStyleSheet("font-size: 16px; font-weight: 600; background: transparent;")
        e2 = QLabel("Right-click a game and pick Move to History.")
        e2.setObjectName("fieldHint")
        e2.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        ev.addWidget(e1)
        ev.addWidget(e2)
        ev.addStretch(1)
        self._restyle_heads()

    def _sync_head_margin(self):
        try:
            sb = self.scroll.verticalScrollBar()
            extra = sb.width() if sb.isVisible() else 0
            self._hh.setContentsMargins(24 + 12, 16, 24 + 8 + extra, 6)
        except RuntimeError:
            pass

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._sync_head_margin)

    @staticmethod
    def _cat_names(row: dict) -> str:
        """The History entry's categories as they're called now; ones that no
        longer exist are left out (a restore wouldn't bring them back)."""
        pairs = _history_cat_pairs(row)
        if not pairs:
            return ""
        try:
            con = db_con()
            have = {cid: nm for cid, nm in con.execute("SELECT id, name FROM categories")}
            ids = _resolve_history_cats(con, pairs)
            con.close()
        except Exception:
            return ""
        return ", ".join(have[i] for i in ids if i in have)

    @staticmethod
    def _where(row: dict) -> str:
        """Type and where it lived: 'Steam · AppID 620', 'Proton · ~/Games/X'."""
        gt = row.get("game_type") or ""
        if gt == "steam":
            return f"Steam · AppID {row.get('store_key') or row.get('exe_path') or '?'}"
        kind = _HIST_TYPE.get(gt, gt.title())
        where = _home_short(row.get("install_dir") or row.get("exe_path") or "")
        return f"{kind} · {where}" if kind else where

    def refresh(self):
        self._rows = history_rows()
        self.last_count = len(self._rows)
        self.view_count.emit(self.last_count)
        self._rebuild()

    def set_filter(self, text: str, *, refresh: bool = True):
        self._filter_raw = text or ""
        self._filter = self._filter_raw.strip().lower()
        if refresh:
            self._rebuild()

    def filter_text(self) -> str:
        return getattr(self, "_filter_raw", "")

    def _sort_by(self, key: str):
        k, desc = self._sort
        self._sort = (key, not desc) if key == k else (key, key != "name" and key != "type")
        self._restyle_heads()
        self._rebuild()

    def _restyle_heads(self):
        k, desc = self._sort
        for key, text, _w in _HIST_COLS:
            b = self._heads[key]
            b.setText(text.upper() + ((" ↓" if desc else " ↑") if key == k else ""))
            col = _t("#e4e4e7", "#18181b") if key == k else _t("#71717a", "#71717a")
            b.setStyleSheet(
                "QPushButton#histHead { background: transparent; border: none;"
                " padding: 0; text-align: left; font-size: 13px; font-weight: 700;"
                f" letter-spacing: 1px; color: {col}; }}")

    def _sort_key(self, r: dict):
        k = self._sort[0]
        if k == "name":
            return (r.get("name") or "").lower()
        if k == "type":
            return (_HIST_TYPE.get(r.get("game_type") or "", r.get("game_type") or ""),
                    (r.get("name") or "").lower())
        if k == "last":
            return int(r.get("last_session_minutes") or 0)
        if k == "total":
            return int(r.get("playtime_minutes") or 0)
        if k == "played":
            return r.get("last_played") or ""
        return r.get("moved_at") or ""

    def _rebuild(self):
        self._body.setUpdatesEnabled(False)
        try:
            while self._lay.count():
                it = self._lay.takeAt(0)
                w = it.widget()
                if w is not None and w is not self._empty:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            rows = [r for r in self._rows
                    if not self._filter or self._filter in (r.get("name") or "").lower()]
            rows.sort(key=self._sort_key, reverse=self._sort[1])
            if not rows:
                if self._filter and self._rows:
                    self._empty.findChildren(QLabel)[0].setText("No matches")
                    self._empty.findChildren(QLabel)[1].setText("")
                else:
                    self._empty.findChildren(QLabel)[0].setText("History is empty")
                    self._empty.findChildren(QLabel)[1].setText(
                        "Right-click a game and pick Move to History.")
                self._lay.addWidget(self._empty)
                self._empty.show()
            else:
                self._empty.hide()
                for i, r in enumerate(rows):
                    w = _HistRow(r, self)
                    w._last = i == len(rows) - 1
                    self._lay.addWidget(w)
                self._lay.addStretch(1)
        finally:
            self._body.setUpdatesEnabled(True)

    def v2_restyle(self):
        self._restyle_heads()
        self._rebuild()

    def _change_icon(self, row: dict):
        """Right-click › Change icon…: the art window with only its Icons row
        (SteamGridDB search, a file of your own, or Remove). Saved straight
        to covers/icons/history_<id>.png, next to the Library's icons."""
        from .art_dialogs import ArtPickerDialog
        from .art_workers import SGDBWorker
        from .common import ART_PATH
        from .db import _save_icon_bytes
        hid, name = int(row["id"]), row.get("name") or ""
        cur = (row.get("icon_path") or "").strip()
        key = clean_sgdb_key(get_setting("sgdb_key"))
        dlg = ArtPickerDialog(key, name, {"icon": cur if cur and Path(cur).is_file() else ""},
                              self.window(), only=("icon",))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        sel = dlg.choice().get("icon")
        if not sel:
            return
        dest = ART_PATH / "icons" / f"history_{hid}.png"

        def _store(path: str):
            try:
                con = db_con()
                con.execute("UPDATE history SET icon_path=? WHERE id=?", (path, hid))
                con.commit()
                con.close()
                if cur and cur != path:
                    Path(cur).unlink(missing_ok=True)     # an older file name
            except Exception as e:
                _NAGOLog.session(f"[history] icon for {hid}: {e}")
            self.refresh()

        if sel[0] == "clear":
            if dest.is_file():
                dest.unlink(missing_ok=True)
            _store("")
        elif sel[0] == "local":
            try:
                _store(_save_icon_bytes(Path(sel[1]).read_bytes(), hid, name, out=dest))
            except Exception as e:
                NAGOMessageBox.warning(self, "Icon", f"Couldn't use that file:\n{e}")
        else:
            w = SGDBWorker(key)
            if not hasattr(self, "_icon_workers"):
                self._icon_workers = set()
            self._icon_workers.add(w)
            w.finished.connect(lambda w=w: self._icon_workers.discard(w))
            w.finished.connect(w.deleteLater)
            w.icon_downloaded.connect(lambda _i, p: _store(p))
            w.error.connect(lambda e: NAGOMessageBox.warning(
                self, "Icon", f"Couldn't download the icon:\n{e}"))
            w.download_icon(sel[1], hid, name, out=dest)

    def _remove(self, hid: int):
        import html
        row = next((r for r in self._rows if int(r["id"]) == hid), None)
        if row is None:
            return
        owner = {"backup_key": row.get("backup_key"), "history_id": hid}
        dirs = _game_backup_dirs(owner)
        identities = {str(d): _identity(d) for d in dirs}
        name = html.escape(row.get("name") or "")
        box = NAGOMessageBox(
            "warning", "Remove from History",
            f"Remove <b>{name}</b> from History? Your playtime will be kept.",
            parent=self, buttons=("Cancel", "Remove"), default_button="Cancel",
            checkbox_label="Delete save backups" if dirs else "")
        if dirs and box._checkbox is not None:
            n = sum(_dir_size(d) for d in dirs)
            where = _home_short(dirs[0]) if len(dirs) == 1 else f"{len(dirs)} folders"
            box._checkbox.setSwitch(f"{_human_size(n)} · {where}", label="Delete save backups")
            box._checkbox.setChecked(False)
            box._checkbox.setToolTip("\n".join(_home_short(d) for d in dirs))
        box.exec()
        if box.result_label() != "Remove":
            return
        wipe = bool(dirs) and box.checkbox_checked()
        try:
            from .recovery import snapshot
            snapshot("remove-history", name=row.get("name"), entry_id=hid)
            con = db_con()
            if con.execute("DELETE FROM history WHERE id=?", (hid,)).rowcount != 1:
                con.close()
                return
            # History kept a Steam game's OptiScaler settings for a restore.
            opti_id = int(row.get("steam_opti_id") or 0)
            if opti_id and con.execute(
                    "SELECT 1 FROM games WHERE id=? OR steam_opti_id=? UNION ALL "
                    "SELECT 1 FROM history WHERE steam_opti_id=?", (opti_id,) * 3).fetchone():
                opti_id = 0                 # another entry still uses them
            con.commit()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[history] remove {hid}: {e}")
            NAGOMessageBox.critical(self, "Remove from History", str(e))
            return
        if opti_id:
            from .optiscaler import optiscaler_forget_game
            optiscaler_forget_game(opti_id)
        self.prefixes_changed.emit()
        _hi = (row.get("icon_path") or "").strip()
        if _hi and Path(_hi).resolve().is_relative_to(ART_PATH.resolve()):
            try:
                Path(_hi).unlink(missing_ok=True)
            except OSError as exc:
                _NAGOLog.session(f"[history] kept icon: {exc}")
        _NAGOLog.session(f"[history] removed {row.get('name')} from History"
                         + (f"; deleting backups {dirs}" if wipe else ""))
        if wipe:
            paths = [str(d) for d in dirs]
            threading.Thread(target=_wipe_paths, args=(paths, owner, identities), daemon=True).start()
        self.refresh()

class LogsPage(QWidget):
    """Read-only log viewer, four tabs:
      NAGO   — the session log.
      Game   — the last launch: its record, comet's lines (GOG games with
               comet), then the game's own output, followed live.
      Proton — Winetricks and Run in Prefix runs, in order, each under its
               banner.
      Terminal — everything else NAGO and the programs it starts print, as
               a terminal would show it (terminal_capture.py).
    (Was six tabs: Session, Last Launch, Game Log, Winetricks, Run in Prefix,
    comet — the halves of one launch, and tool output in three places.)"""

    TAB_SESSION = 0
    TAB_GAME    = 1
    TAB_PROTON  = 2
    TAB_TERMINAL = 3
    _TERMINAL_EMPTY = "(nothing printed yet)"
    _TERMINAL_OFF = ("(terminal capture is off: NAGO_NO_CAPTURE is set, or "
                     "logs/terminal.log couldn't be opened)")
    _PROTON_EMPTY = "(no Winetricks or Run in Prefix run yet)"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("logsPage")
        self._log_file_path: str = ""
        self._gamelog_offset: int = 0   # bytes of the log already shown (tail tracking)
        self._watcher = None
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 24, 32, 24)
        layout.setSpacing(14)

        # Header
        header_row = QHBoxLayout()
        title = QLabel("Logs")
        title.setObjectName("settingsTitle")
        header_row.addWidget(title)
        header_row.addStretch()

        copy_btn = QPushButton("  Copy to Clipboard")
        copy_btn.setObjectName("secondary")
        copy_btn.setIcon(ph_icon("copy", 22))
        _tight_btn(copy_btn, 32)
        copy_btn.clicked.connect(self._copy_current)
        header_row.addWidget(copy_btn)

        self._clear_btn = QPushButton("  Clear Log")
        self._clear_btn.setObjectName("secondary")
        self._clear_btn.setIcon(ph_icon("eraser", 22))
        _tight_btn(self._clear_btn, 32)
        self._clear_btn.clicked.connect(self._clear_current)
        header_row.addWidget(self._clear_btn)

        layout.addLayout(header_row)

        # Tabs
        self._tabs = QTabWidget()
        self._tabs.setObjectName("dlgTabs")
        layout.addWidget(self._tabs, 1)

        self._session_edit = self._make_text_edit()
        self._tabs.addTab(self._session_edit, "NAGO")
        self._game_edit = self._make_text_edit()
        self._tabs.addTab(self._game_edit, "Game")
        self._proton_edit = self._make_text_edit()
        self._tabs.addTab(self._proton_edit, "Proton")
        self._terminal_edit = self._make_text_edit()
        # Monospace like a terminal; old lines drop off past the cap so a
        # chatty driver can't slow the view down.
        self._terminal_edit.setStyleSheet(
            "font-family: 'JetBrains Mono', 'DejaVu Sans Mono', monospace; font-size: 13px;")
        self._terminal_edit.document().setMaximumBlockCount(5000)
        self._terminal_edit.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self._tabs.addTab(self._terminal_edit, "Terminal")
        terminal_capture.bridge.text_ready.connect(self._append_terminal)

        self._tabs.currentChanged.connect(self._on_tab_changed)
        # Initial state — Session tab is active, clear not applicable
        self._clear_btn.setVisible(False)

    def compact(self):
        """Re-lay for the status-bar drawer: no page title, the log tabs as a
        segmented bar on the Copy/Clear row, tighter margins."""
        lay = self.layout()
        lay.setContentsMargins(24, 8, 20, 10)
        lay.setSpacing(8)
        head = lay.itemAt(0).layout()
        for i in range(head.count()):
            w = head.itemAt(i).widget()
            if isinstance(w, QLabel) and w.objectName() == "settingsTitle":
                w.hide()
        bar, bh = _v2_segbar()
        self._seg_bar = bar
        bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        bh.setContentsMargins(3, 3, 3, 3)
        bh.setSpacing(3)
        self._seg_btns = []
        for i in range(self._tabs.count()):
            b = QPushButton(self._tabs.tabText(i))
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet("padding: 0 12px; font-size: 13px;")
            bh.addWidget(b)
            self._seg_btns.append(b)

        def _sync(idx):
            for k, b in enumerate(self._seg_btns):
                b.setChecked(k == idx)

        def _pick(k):
            # Clicking the active tab would otherwise un-check it (no
            # currentChanged fires to put it back).
            self._tabs.setCurrentIndex(k)
            _sync(self._tabs.currentIndex())
        for k, b in enumerate(self._seg_btns):
            b.clicked.connect(lambda _=False, i=k: _pick(i))
        self._tabs.currentChanged.connect(_sync)
        _sync(self._tabs.currentIndex())
        head.insertWidget(0, bar)
        self._tabs.tabBar().hide()
        self._tabs.setStyleSheet("QTabWidget::pane { border: none; top: 0; }")
        for w in self.findChildren(QPushButton):
            if w.text().strip() == "Copy to Clipboard":
                w.setText("  Copy")
        for w in self.findChildren(QPushButton):
            if w not in self._seg_btns:
                w.setFixedHeight(30)
                # The QSS's 8 px top/bottom padding left 30 px buttons ~12 px
                # for 13 px text: descenders (the g in "Log", the p and y in
                # "Copy") were cut. Height alone sets these now.
                w.setStyleSheet("padding-top: 0; padding-bottom: 0;")

    def restyle(self):
        """Accent/theme are baked into the segment bar's stylesheet."""
        bar = getattr(self, "_seg_bar", None)
        if bar is not None:
            _v2_segbar_restyle(bar)

    def _make_text_edit(self) -> QTextEdit:
        te = QTextEdit()
        te.setReadOnly(True)
        te.setObjectName("logView")
        return te

    def set_log_file(self, path: str):
        """Called when a new game is launched — update the watched log file."""
        self._log_file_path = path
        self._gamelog_offset = 0   # new file — read from the top next time
        # Game tab showing and the drawer open: switch to the new launch now;
        # a closed drawer picks it up on open (refresh).
        if self._tabs.currentIndex() == self.TAB_GAME and self.isVisible():
            self._start_watcher()
            self._read_gamelog(full=True)

    def _on_tab_changed(self, idx: int):
        if idx == self.TAB_GAME:
            self._start_watcher()
            self._read_gamelog(full=True)
        else:
            self._stop_watcher()
            self._refresh_current(idx)
        self._clear_btn.setVisible(idx != self.TAB_SESSION)
        self._clear_btn.setText("  Clear")
        self._clear_btn.setIcon(ph_icon("eraser", 22))

    def _start_watcher(self):
        """Start watching the current log file for changes."""
        self._stop_watcher()
        if not self._log_file_path or not Path(self._log_file_path).exists():
            return
        from PyQt6.QtCore import QFileSystemWatcher
        self._watcher = QFileSystemWatcher([self._log_file_path])
        self._watcher.fileChanged.connect(self._on_log_changed)

    def _stop_watcher(self):
        if self._watcher:
            self._watcher.fileChanged.disconnect()
            self._watcher = None

    def _on_log_changed(self, path: str):
        """File changed — append only the new bytes."""
        self._read_gamelog()

    def _game_head(self) -> str:
        """The Game tab above the live output: the launch record, then
        comet's lines when comet ran for it. Rebuilt on every full read
        (opening the tab, a new launch, the game exiting) — not line by
        line, so the output below never jumps while you read it."""
        parts = ["── Launch ──", _NAGOLog.launch_text(), ""]
        if _NAGOLog._dupe_count:
            parts += [f"── Duplicate names ({_NAGOLog._dupe_count}) ──",
                      *_NAGOLog._dupe_lines, ""]
        if _NAGOLog._comet_lines:
            parts += ["── comet ──", _NAGOLog.comet_text(), ""]
        parts.append("── Output ──")
        return "\n".join(parts) + "\n"

    def _read_gamelog(self, full: bool = False):
        edit = self._game_edit
        if not self._log_file_path:
            edit.setPlainText(self._game_head() + "(no game launched yet)")
            self._gamelog_offset = 0
            return
        p = Path(self._log_file_path)
        if not p.exists():
            edit.setPlainText(self._game_head() + f"(log file not found: {p.name})")
            self._gamelog_offset = 0
            return
        try:
            size = p.stat().st_size
            # Full rebuild: caller asked for it, or the file shrank (rotated /
            # truncated) so our byte offset is no longer valid.
            if full or size < self._gamelog_offset:
                data = p.read_bytes()
                self._gamelog_offset = len(data)
                edit.setPlainText(self._game_head() + data.decode(errors="replace"))
                sb = edit.verticalScrollBar()
                sb.setValue(sb.maximum())
                return
            if size == self._gamelog_offset:
                return  # nothing new since last read
            # Incremental: only the bytes appended since last time, tacked on
            # the end (the output is the last section) without a rebuild.
            with open(p, "rb") as f:
                f.seek(self._gamelog_offset)
                chunk = f.read()
            self._gamelog_offset += len(chunk)
            if not chunk:
                return
            sb = edit.verticalScrollBar()
            # Only follow the tail if the user was already at the bottom; a small
            # tolerance absorbs rounding so "near bottom" still counts.
            at_bottom = sb.value() >= sb.maximum() - 4
            cursor = edit.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            cursor.insertText(chunk.decode(errors="replace"))
            if at_bottom:
                sb.setValue(sb.maximum())
        except Exception as e:
            edit.setPlainText(self._game_head() + f"(error reading log: {e})")
            self._gamelog_offset = 0

    def refresh(self):
        """Refresh whichever tab is active."""
        self._on_tab_changed(self._tabs.currentIndex())

    def _refresh_current(self, idx: int):
        if idx == self.TAB_SESSION:
            self._session_edit.setPlainText(_NAGOLog.session_text())
            self._session_edit.moveCursor(self._session_edit.textCursor().MoveOperation.Start)
        elif idx == self.TAB_PROTON:
            self._proton_edit.setPlainText(_NAGOLog.proton_text())
            sb = self._proton_edit.verticalScrollBar()
            sb.setValue(sb.maximum())
        elif idx == self.TAB_TERMINAL:
            self._terminal_edit.setPlainText(
                terminal_capture.text() or (self._TERMINAL_EMPTY if terminal_capture.active()
                                            else self._TERMINAL_OFF))
            sb = self._terminal_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _append_terminal(self, chunk: str):
        """New terminal output, live — only while the tab is on screen; it
        is rebuilt from the buffer when you switch to it."""
        if self._tabs.currentIndex() != self.TAB_TERMINAL or not self.isVisible():
            return
        edit = self._terminal_edit
        if edit.document().blockCount() <= 1 and edit.toPlainText() in (
                self._TERMINAL_EMPTY, self._TERMINAL_OFF):
            edit.clear()
        sb = edit.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        cur = edit.textCursor()
        cur.movePosition(cur.MoveOperation.End)
        cur.insertText(chunk)
        if at_bottom:
            sb.setValue(sb.maximum())

    def _append_proton(self, line: str):
        """One Winetricks or Run in Prefix line, live, on the Proton tab."""
        if self._proton_edit.toPlainText() == self._PROTON_EMPTY:
            self._proton_edit.clear()
        self._proton_edit.moveCursor(self._proton_edit.textCursor().MoveOperation.End)
        self._proton_edit.insertPlainText(line + "\n")
        sb = self._proton_edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def append_prefix_line(self, line: str):
        self._append_proton(line)

    def append_winetricks_line(self, line: str):
        # Same stamp the stored line got, so the live view matches a reopen.
        self._append_proton(f"[{_NAGOLog._ts()}]  {line}")

    def _copy_current(self):
        idx = self._tabs.currentIndex()
        if idx == self.TAB_SESSION:
            text = _NAGOLog.session_text()
        elif idx == self.TAB_PROTON:
            text = _NAGOLog.proton_text()
        elif idx == self.TAB_TERMINAL:
            text = terminal_capture.text()
        else:
            text = self._game_edit.toPlainText()    # record + comet + output, one paste
        QApplication.clipboard().setText(text)

    def _clear_current(self):
        idx = self._tabs.currentIndex()
        if idx == self.TAB_GAME:
            # Record and comet go; the output view empties and keeps
            # following from here (the game's log file itself is untouched).
            _NAGOLog.clear_launch()
            _NAGOLog.clear_comet()
            self._game_edit.clear()
        elif idx == self.TAB_PROTON:
            _NAGOLog.clear_proton()
            self._proton_edit.setPlainText(_NAGOLog.proton_text())
        elif idx == self.TAB_TERMINAL:
            # The view and its buffer; logs/terminal.log keeps everything.
            terminal_capture.clear()
            self._terminal_edit.setPlainText(self._TERMINAL_EMPTY)
