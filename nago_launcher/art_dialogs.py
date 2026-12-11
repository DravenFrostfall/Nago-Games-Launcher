"""Cover/art pickers and VNDB workers."""

import collections
import io
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QPoint, QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QBrush, QColor, QCursor, QFont, QFontMetrics, QImage, QPainter, QPainterPath,
    QPen, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMenu, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .common import (
    _force_ipv4, _img_session, _is_net_unreachable, _pil_image, _requests,
)
from .logs import _NAGOLog
from .db import db_con, load_config, merge_save_config
from .theme import _current_theme, _t, DARK_TOKENS, LIGHT_TOKENS
from .icons import ph_icon
from .widgets_base import _ElideLabel, _NAGODialog, NAGOMessageBox
from .menus import _make_menu_row, _menu_stylesheet, _MenuHoverSync
from .threads import _NAGOThread
from .art_workers import SGDBWorker
from .combos import NAGOComboBox
from .widgets import NAGOChoiceBar
from . import tooltips as tips


# ── VNDB Worker ───────────────────────────────────────────────────────────────
class VNDBWorker(_NAGOThread):
    """Searches VNDB for VN cover images. No API key required for reads.
    Returns a list of dicts with keys: title, url.
    Images with sexual rating > 1.0 are filtered out.
    """
    results_ready = pyqtSignal(list)
    error         = pyqtSignal(str)

    ENDPOINT = "https://api.vndb.org/kana/vn"

    def __init__(self, query: str):
        super().__init__()
        self.query = query

    def run(self):
        try:
            payload = {
                "filters":  ["search", "=", self.query],
                "fields":   "id, title, image.url, image.sexual, image.dims",
                "results":  10,
                "sort":     "searchrank",
            }
            r = _requests().post(
                self.ENDPOINT,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=15,
            )
            if r.status_code != 200:
                self.error.emit(f"HTTP {r.status_code}")
                return
            data = r.json()
            covers = []
            for vn in data.get("results", []):
                img = vn.get("image")
                if not img or not img.get("url"):
                    continue
                # Skip sexually explicit images (rating scale 0-2; >1.0 = explicit)
                if (img.get("sexual") or 0) > 1.0:
                    continue
                dims = img.get("dims") or [0, 0]
                covers.append({
                    "id":     vn.get("id", ""),
                    "title":  vn.get("title", ""),
                    "url":    img["url"],
                    "width":  dims[0],
                    "height": dims[1],
                })
            self.results_ready.emit(covers)
        except Exception as exc:
            self.error.emit(str(exc))


class VNDBArtWorker(_NAGOThread):
    """Every piece of art VNDB holds for one VN: its screenshots and all its
    releases' images — package front / back / inside / side / media and
    digital art. VNDB has no banner art, so these are what a hero can be
    framed from (and extra cover candidates for the cover picker).

    Same filter as VNDBWorker: images voters rate as explicit (sexual > 1.0)
    are dropped. Two requests (/vn for screenshots, /release for release
    images); no API key needed. Emits a list of dicts: url, thumb, width,
    height, kind ("screenshot" or a release image type)."""
    results_ready = pyqtSignal(list)
    error         = pyqtSignal(str)

    VN_URL      = "https://api.vndb.org/kana/vn"
    RELEASE_URL = "https://api.vndb.org/kana/release"

    def __init__(self, vn_id: str):
        super().__init__()
        self.vn_id = vn_id

    @staticmethod
    def _keep(img: dict) -> bool:
        return bool(img and img.get("url")) and (img.get("sexual") or 0) <= 1.0

    def run(self):
        try:
            req = _requests()
            hdr = {"Content-Type": "application/json"}
            out, seen = [], set()

            def _add(img, kind):
                if not self._keep(img) or img["url"] in seen:
                    return
                seen.add(img["url"])
                dims = img.get("dims") or [0, 0]
                out.append({"url": img["url"], "thumb": img.get("thumbnail") or img["url"],
                            "width": dims[0], "height": dims[1], "kind": kind})

            r = req.post(self.VN_URL, headers=hdr, timeout=15, json={
                "filters": ["id", "=", self.vn_id],
                "fields":  "screenshots.url, screenshots.dims, screenshots.sexual,"
                           " screenshots.thumbnail",
            })
            if r.status_code == 200:
                for vn in r.json().get("results", []):
                    for sc in vn.get("screenshots") or []:
                        _add(sc, "screenshot")

            r = req.post(self.RELEASE_URL, headers=hdr, timeout=15, json={
                "filters": ["vn", "=", ["id", "=", self.vn_id]],
                "fields":  "images.url, images.dims, images.sexual, images.type,"
                           " images.photo, images.thumbnail",
                "results": 100,
            })
            if r.status_code == 200:
                for rel in r.json().get("results", []):
                    for im in rel.get("images") or []:
                        # Photos of a physical box are someone's snapshot, not
                        # the art — skip them; scans and digital art stay.
                        if im.get("photo"):
                            continue
                        _add(im, im.get("type") or "release")
            self.results_ready.emit(out)
        except Exception as exc:
            self.error.emit(str(exc))


# ── Cover Picker Dialog ────────────────────────────────────────────────────────
class CoverPickerDialog(_NAGODialog):
    cover_selected = pyqtSignal(str)   # URL (remote)
    cover_local    = pyqtSignal(str)   # local file path chosen by user
    cover_cleared  = pyqtSignal()      # user explicitly chose "No Cover"

    SOURCE_SGDB = "sgdb"
    SOURCE_VNDB = "vndb"

    # Worker teardown is handled by _teardown_workers() → each worker's
    # stop_safely() (defined on the _NAGOThread base). A worker still mid-
    # request when the dialog closes gets parked in _NAGOThread._orphans so
    # it outlives the dialog and finishes detached, instead of being
    # destroyed while running — which is what aborted the process before.

    def __init__(self, api_key: str, game_name: str, parent=None, kind: str = "cover"):
        super().__init__(parent)
        self.api_key        = api_key
        self.game_name      = game_name
        self._source        = self.SOURCE_SGDB
        # kind="hero": the same picker for the Edit dialog's wide banner art.
        # Wide thumbnails and hero-worded buttons. VNDB has no banner art, so
        # there its screenshots and release art are offered to frame from.
        # kind="icon": square SteamGridDB icons for the History list. SGDB
        # only — VNDB has no icons.
        self._kind          = kind if kind in ("hero", "icon") else "cover"
        self._noun          = {"hero": "Hero", "icon": "Icon"}.get(self._kind, "Cover")
        self.setWindowTitle(f"Pick {self._noun} Art")
        self.setMinimumSize(700, 740)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._sgdb_results  = []
        self._selected_url  = ""   # URL of last cover clicked (any source)
        self._selected_thumb = None  # CoverThumb widget of last selection
        self._search_gen    = 0    # incremented on each new search; stale results are discarded
        self._worker        = None  # active search worker; nulled by finished signal
        self._cworker       = None  # active cover fetch worker; nulled by finished signal
        self._aworker       = None  # active VNDB art worker; nulled by finished signal
        self._build()
        self._has_api_key = bool(api_key.strip())
        self._search_started = False  # guard: auto-search fires once in showEvent

    def showEvent(self, event):
        super().showEvent(event)
        if not self._search_started:
            self._search_started = True
            self._do_search(self.game_name)

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        layout = QVBoxLayout(root)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)

        title = QLabel(f"Pick {self._noun} Art")
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        # ── Search row ────────────────────────────────────────────────────
        row = QHBoxLayout()
        self.search_input = QLineEdit(self.game_name)
        self.search_input.setObjectName("search")
        self.search_input.returnPressed.connect(lambda: self._do_search(self.search_input.text()))
        search_btn = QPushButton("Search")
        search_btn.setObjectName("primary")
        search_btn.clicked.connect(lambda: self._do_search(self.search_input.text()))
        row.addWidget(self.search_input)
        row.addWidget(search_btn)
        layout.addLayout(row)

        # ── Source + game combo row ───────────────────────────────────────
        # "Source" label | [SteamGridDB] [VNDB] segmented toggle | game combo
        source_row = QHBoxLayout()
        source_row.setSpacing(8)

        source_lbl = QLabel("Source")
        source_lbl.setObjectName("fieldHintSm")
        source_row.addWidget(source_lbl)
        source_row.setSpacing(6)

        seg_frame = NAGOChoiceBar(("SGDB", "VNDB"), height=24)   # 32 tall, like the box beside it
        seg_frame.setFixedWidth(170)
        self._btn_sgdb, self._btn_vndb = seg_frame.button(0), seg_frame.button(1)
        seg_frame.changed.connect(lambda k: self._set_source(
            self.SOURCE_SGDB if k == 0 else self.SOURCE_VNDB))
        source_row.addWidget(seg_frame)
        if self._kind == "icon":
            seg_frame.hide()

        # Game combo — stretches to fill remaining row width
        self.game_combo = NAGOComboBox()
        self.game_combo.setObjectName("dlgCombo")
        self.game_combo.setPlaceholderText("Select game…")
        self.game_combo.currentIndexChanged.connect(self._on_game_selected)
        source_row.addWidget(self.game_combo, 1)

        layout.addLayout(source_row)

        # ── Status ────────────────────────────────────────────────────────
        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("dialogMuted")
        layout.addWidget(self.status_lbl)

        # ── Covers grid scroll ────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.covers_container = QWidget()
        self.covers_grid = QGridLayout(self.covers_container)
        self.covers_grid.setSpacing(10)
        scroll.setWidget(self.covers_container)
        layout.addWidget(scroll)

        # ── Local file row ────────────────────────────────────────────────
        local_frame = QFrame()
        local_frame.setObjectName("settingsSection")
        lf = QHBoxLayout(local_frame)
        lf.setContentsMargins(12, 10, 12, 10)
        lf.setSpacing(8)
        local_lbl = QLabel("Local image:")
        local_lbl.setObjectName("fieldHintSm")
        lf.addWidget(local_lbl)
        self.local_path_input = QLineEdit()
        self.local_path_input.setObjectName("dlgInput")
        self.local_path_input.setPlaceholderText("Browse or paste a path — takes priority over online sources")
        self.local_path_input.textChanged.connect(self._update_selection_label)
        local_browse_btn = QPushButton("Browse…")
        local_browse_btn.setObjectName("secondary")
        local_browse_btn.clicked.connect(self._browse_local)
        lf.addWidget(self.local_path_input, 1)
        lf.addWidget(local_browse_btn)
        layout.addWidget(local_frame)

        # ── Footer: selection status + action buttons ─────────────────────
        footer = QHBoxLayout()
        self.selection_lbl = QLabel("Nothing selected")
        self.selection_lbl.setObjectName("selectionStatus")
        footer.addWidget(self.selection_lbl, 1)
        no_cover_btn = QPushButton(f"No {self._noun}")
        no_cover_btn.setObjectName("secondary")
        no_cover_btn.setToolTip(tips.art_remove(self._kind))
        no_cover_btn.clicked.connect(self._clear_cover)
        footer.addWidget(no_cover_btn)
        cancel_btn = QPushButton("  Cancel")
        cancel_btn.setIcon(ph_icon("x", 22))
        cancel_btn.setObjectName("secondary")
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)
        self.save_btn = QPushButton(f"  Save {self._noun}")
        self.save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        self.save_btn.setObjectName("primary")
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._commit_selection)
        footer.addWidget(self.save_btn)
        layout.addLayout(footer)

    def _browse_local(self):
        """Cover picker — dedicated last_cover_dir, NOT the shared
        last_browse_dir.

        Eight browse sites share last_browse_dir, and that is right for seven
        of them: executables, install folders, the prefixes root and the NW.js
        runtime all live in the same part of the filesystem, so inheriting each
        other's last location is useful. Cover art does not — it comes from
        ~/Pictures or a downloads folder. Sharing the key meant picking a cover
        sent the next Add Game browse to ~/Pictures, and browsing for an exe
        sent the next cover dialog into the games folder.

        Same precedent as the dedicated Proton-install key (see _browse_proton_
        archive): a browse whose natural directory is unrelated gets its own.

        Falls back to last_browse_dir when last_cover_dir has never been set,
        so the first use after upgrading is no worse than before; it never
        writes back to the shared key.
        """
        cfg = load_config()
        start_dir = (cfg.get("last_cover_dir", "")
                     or cfg.get("last_browse_dir", "")
                     or str(Path.home()))
        path, _ = QFileDialog.getOpenFileName(
            self, f"Select {self._noun} Image", start_dir,
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)"
        )
        if path:
            merge_save_config({"last_cover_dir": str(Path(path).parent)})
            self.local_path_input.setText(path)

    def _update_selection_label(self):
        """Refresh the footer status label and Save button state."""
        local = self.local_path_input.text().strip()
        if local:
            name = Path(local).name
            self.selection_lbl.setText(f"📁  Local: {name}  (takes priority)")
            self.selection_lbl.setProperty("status", "ok")
            self.save_btn.setEnabled(True)
        elif self._selected_url:
            w = getattr(self._selected_thumb, "img_w", 0)
            h = getattr(self._selected_thumb, "img_h", 0)
            size_str = f"  \u00b7  {w}\u00d7{h}" if w and h else ""
            self.selection_lbl.setText(f"Selected{size_str}")
            self.selection_lbl.setProperty("status", "selected")
            self.save_btn.setEnabled(True)
        else:
            self.selection_lbl.setText("Nothing selected")
            self.selection_lbl.setProperty("status", "")
            self.save_btn.setEnabled(False)
        self.selection_lbl.style().unpolish(self.selection_lbl)
        self.selection_lbl.style().polish(self.selection_lbl)

    def _clear_cover(self):
        """Emit cover_cleared and close."""
        self.cover_cleared.emit()
        self.accept()

    def _commit_selection(self):
        """Save Cover clicked — local path wins over online source if both are set."""
        local = self.local_path_input.text().strip()
        if local:
            if not Path(local).exists():
                NAGOMessageBox.warning(self, "File Not Found", f"Could not find:\n{local}")
                return
            self.cover_local.emit(local)
        elif self._selected_url:
            self.cover_selected.emit(self._selected_url)
        self.accept()

    def _set_source(self, source: str):
        """Switch the active source, update button states, re-run the search."""
        self._source = source
        self._btn_sgdb.setChecked(source == self.SOURCE_SGDB)
        self._btn_vndb.setChecked(source == self.SOURCE_VNDB)
        self._selected_url = ""
        self._update_selection_label()
        self._do_search(self.search_input.text())

    def _do_search(self, query: str):
        if not query.strip():
            return
        self._search_gen += 1          # invalidate any in-flight results
        gen = self._search_gen
        self.game_combo.clear()
        self._clear_covers()
        self._selected_url = ""
        self._update_selection_label()
        if self._source == self.SOURCE_VNDB:
            self._do_search_vndb(query, gen)
        else:
            self._do_search_sgdb(query, gen)

    def _do_search_sgdb(self, query: str, gen: int):
        if not self._has_api_key:
            self.status_lbl.setText(
                "No SteamGridDB API key — add one in Settings, or use VNDB / a local image."
            )
            return
        # Stop any in-flight search worker before starting a new one
        if self._worker is not None:
            # stop_safely(): blocking network worker — quit()+deleteLater()
            # would destroy it mid-request and abort. Parks if still running.
            self._worker.stop_safely()
            self._worker = None
        self.status_lbl.setText("Searching SteamGridDB…")
        self._worker = SGDBWorker(self.api_key)
        self._worker.results_ready.connect(
            lambda results: self._on_sgdb_search_results(results, gen)
        )
        self._worker.error.connect(lambda e: self.status_lbl.setText(f"Error: {e}"))
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(lambda: setattr(self, "_worker", None))
        self._worker.search_game(query)

    def _do_search_vndb(self, query: str, gen: int):
        if self._worker is not None:
            self._worker.stop_safely()
            self._worker = None
        self.status_lbl.setText("Searching VNDB…")
        self.game_combo.setEnabled(False)
        self._worker = VNDBWorker(query)
        self._worker.results_ready.connect(lambda covers: self._on_vndb_results(covers, gen))
        self._worker.error.connect(lambda e: (
            self.status_lbl.setText(f"VNDB error: {e}"),
            self.game_combo.setEnabled(True),
        ))
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(lambda: setattr(self, "_worker", None))
        self._worker.start()

    def _on_sgdb_search_results(self, results, gen: int):
        if gen != self._search_gen:
            return   # stale — a newer search superseded this one
        self._sgdb_results = results
        self.game_combo.clear()
        self.game_combo.setEnabled(True)
        if not results:
            self.status_lbl.setText("No games found on SteamGridDB.")
            return
        for g in results:
            self.game_combo.addItem(g.get("name", ""), userData=g.get("id"))

        # Auto-pick the closest match.
        # Strategy: case-insensitive exact title match wins, then prefix match,
        # then substring match. Otherwise the first result (SGDB returns most-relevant first).
        query = self.search_input.text().strip().lower()
        best_idx = 0  # default to first/most-relevant result
        if query:
            exact_idx = -1
            prefix_idx = -1
            for i, g in enumerate(results):
                title = (g.get("name") or "").strip().lower()
                if title == query:
                    exact_idx = i
                    break
                if prefix_idx < 0 and title.startswith(query):
                    prefix_idx = i
            if exact_idx >= 0:
                best_idx = exact_idx
            elif prefix_idx >= 0:
                best_idx = prefix_idx

        match_label = results[best_idx].get("name", "")
        self.status_lbl.setText(
            f"Found {len(results)} game(s) on SteamGridDB. Auto-selected: {match_label}"
        )
        # Setting the index will fire _on_game_selected, which fetches the covers
        self.game_combo.setCurrentIndex(best_idx)

    def _on_vndb_results(self, covers, gen: int):
        """VNDB returns one cover per VN. Store them, populate the combo,
        then show the best-matching cover automatically."""
        if gen != self._search_gen:
            return   # stale — a newer search superseded this one
        self.game_combo.setEnabled(True)
        self._clear_covers()
        self._vndb_covers = covers
        if not covers:
            self.status_lbl.setText("No results found on VNDB.")
            return
        # Populate combo — selecting an entry shows that VN's single cover
        self.game_combo.blockSignals(True)
        self.game_combo.clear()
        for i, cover in enumerate(covers):
            self.game_combo.addItem(cover.get("title", f"Result {i+1}"), userData=i)
        self.game_combo.blockSignals(False)
        # Auto-select the closest title match, same strategy as SGDB
        query = self.search_input.text().strip().lower()
        best_idx = 0
        if query:
            for i, cover in enumerate(covers):
                title = (cover.get("title") or "").strip().lower()
                if title == query:
                    best_idx = i
                    break
                if title.startswith(query) and best_idx == 0:
                    best_idx = i
        self.game_combo.setCurrentIndex(best_idx)
        self._show_vndb_cover(best_idx)
        self.status_lbl.setText(
            f"Found {len(covers)} result(s) on VNDB. Auto-selected: {covers[best_idx].get('title', '')}"
        )

    # Which VNDB art fits each picker best goes first; the rest follows.
    _VNDB_ORDER = {
        "hero":  ("screenshot", "pkgcontent", "dig", "pkgback", "cover",
                  "pkgfront", "pkgside", "pkgmed"),
        "cover": ("cover", "pkgfront", "dig", "pkgback", "pkgcontent",
                  "screenshot", "pkgside", "pkgmed"),
    }
    _VNDB_KIND_LABEL = {
        "screenshot": "Screenshot", "pkgfront": "Package front",
        "pkgback": "Package back", "pkgcontent": "Package inside",
        "pkgside": "Package side", "pkgmed": "Disc / media",
        "dig": "Digital art", "cover": "Main cover",
    }

    def _show_vndb_cover(self, idx):
        """Show the VNDB result at idx: its main cover straight away, then
        every screenshot and release image VNDB has for it."""
        self._clear_covers()
        covers = getattr(self, "_vndb_covers", [])
        if idx < 0 or idx >= len(covers):
            return
        cover = covers[idx]
        self._vndb_art = [{"url": cover["url"], "thumb": cover["url"],
                           "width": cover.get("width", 0), "height": cover.get("height", 0),
                           "kind": "cover"}]
        self._render_vndb_art()
        vid = cover.get("id")
        if not vid:
            return
        if self._aworker is not None:
            self._aworker.stop_safely()
            self._aworker = None
        gen = self._search_gen
        self.status_lbl.setText(f"Fetching all VNDB art for {cover.get('title', '')}\u2026")
        self._aworker = VNDBArtWorker(vid)
        self._aworker.results_ready.connect(
            lambda art, g=gen, i=idx: self._on_vndb_art(art, g, i))
        self._aworker.error.connect(lambda e: self.status_lbl.setText(f"VNDB error: {e}"))
        self._aworker.finished.connect(self._aworker.deleteLater)
        self._aworker.finished.connect(lambda: setattr(self, "_aworker", None))
        self._aworker.start()

    def _on_vndb_art(self, art: list, gen: int, idx: int):
        if gen != self._search_gen or self.game_combo.currentIndex() != idx:
            return   # stale — another search or VN was picked since
        main = self._vndb_art[:1]
        known = {a["url"] for a in main}
        self._vndb_art = main + [a for a in art if a["url"] not in known]
        self._render_vndb_art()

    def _render_vndb_art(self):
        """Lay VNDB art out in labelled groups — Screenshots, Release art,
        Main cover — each starting on its own row, so in-game shots and
        designed art never mix. Group order follows what fits the picker."""
        self._clear_covers()
        order = self._VNDB_ORDER.get(self._kind, self._VNDB_ORDER["cover"])
        _hero = self._kind == "hero"
        cols = 2 if _hero else 4
        rel_kinds = [k for k in order if k not in ("screenshot", "cover")]
        groups = {"screenshot": ("Screenshots", ["screenshot"]),
                  "release":    ("Release art \u00b7 package & digital", rel_kinds),
                  "cover":      ("Main cover", ["cover"])}
        seq = (("screenshot", "release", "cover") if _hero
               else ("cover", "release", "screenshot"))
        row = 0
        counts = {}
        for g in seq:
            title, kinds = groups[g]
            items = sorted((a for a in self._vndb_art if a["kind"] in kinds),
                           key=lambda a: kinds.index(a["kind"]))
            counts[g] = len(items)
            if not items:
                continue
            hdr = QLabel(f"{title.upper()}  \u00b7  {len(items)}")
            hdr.setObjectName("sectionLabel")
            hdr.setContentsMargins(2, 8 if row else 0, 0, 2)
            self.covers_grid.addWidget(hdr, row, 0, 1, cols)
            row += 1
            for i, a in enumerate(items):
                r, c = divmod(i, cols)
                # Hero tiles are 300 px wide — VNDB's own thumbnails are
                # ~256 px and upscale blurry, so wide tiles load the full image.
                t = CoverThumb(a["url"] if _hero else a["thumb"], a["url"],
                               a.get("width", 0), a.get("height", 0),
                               size=(300, 97) if _hero else (140, 200))
                t.setToolTip(f"{self._VNDB_KIND_LABEL.get(a['kind'], a['kind'])}"
                             f" \u00b7 {a.get('width', 0)}\u00d7{a.get('height', 0)}")
                t.selected.connect(self._cover_chosen)
                if a["url"] == self._selected_url:
                    t.set_selected(True)
                self.covers_grid.addWidget(t, row + r, c)
            row += (len(items) + cols - 1) // cols
        self.status_lbl.setText(
            f"{len(self._vndb_art)} image(s) on VNDB \u2014 {counts.get('screenshot', 0)} "
            f"screenshot(s), {counts.get('release', 0)} release image(s), main cover")

    def _on_game_selected(self, idx):
        if self._source == self.SOURCE_VNDB:
            self._show_vndb_cover(idx)
            return
        if idx < 0 or idx >= len(self._sgdb_results):
            return
        gid = self._sgdb_results[idx].get("id")
        if not gid:
            return
        self.status_lbl.setText({"hero": "Fetching heroes…", "icon": "Fetching icons…"}
                                .get(self._kind, "Fetching covers…"))
        self._clear_covers()
        if self._cworker is not None:
            self._cworker.stop_safely()
            self._cworker = None
        self._cworker = SGDBWorker(self.api_key)
        self._cworker.covers_ready.connect(self._on_covers_ready)
        self._cworker.error.connect(lambda e: self.status_lbl.setText(f"Error: {e}"))
        self._cworker.finished.connect(self._cworker.deleteLater)
        self._cworker.finished.connect(lambda: setattr(self, "_cworker", None))
        if self._kind == "hero":
            self._cworker.fetch_heroes(gid)
        elif self._kind == "icon":
            self._cworker.fetch_icons(gid)
        else:
            self._cworker.fetch_covers(gid)

    def _on_covers_ready(self, covers):
        self._clear_covers()
        _plural = {"hero": "heroes", "icon": "icons"}.get(self._kind, "covers")
        if not covers:
            self.status_lbl.setText(f"No {_plural} found.")
            return
        _hero = self._kind == "hero"
        _icon = self._kind == "icon"
        self.status_lbl.setText(f"{len(covers)} {self._noun.lower()}(s) available — click to select")
        cols = 2 if _hero else 6 if _icon else 4
        for i, cover in enumerate(covers):
            row, col = divmod(i, cols)
            thumb_lbl = CoverThumb(cover["thumb"], cover["url"],
                                     cover.get("width", 0), cover.get("height", 0),
                                     size=(300, 97) if _hero else (88, 88) if _icon else (140, 200))
            thumb_lbl.selected.connect(self._cover_chosen)
            self.covers_grid.addWidget(thumb_lbl, row, col)

    def _clear_covers(self):
        while self.covers_grid.count():
            item = self.covers_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _cover_chosen(self, url: str):
        """Cover clicked (any source) — record it and update footer. Doesn't close yet."""
        self._selected_url = url
        self._selected_thumb = None
        # Find the thumb widget for dimension lookup
        for i in range(self.covers_grid.count()):
            w = self.covers_grid.itemAt(i).widget()
            if isinstance(w, CoverThumb):
                w.set_selected(w.full_url == url)
                if w.full_url == url:
                    self._selected_thumb = w
        self._update_selection_label()

    def _teardown_workers(self):
        """Stop both worker threads before the dialog is destroyed, via the
        base class's stop_safely() (disconnect + quit + brief wait, then park
        if still running). This is the guard that prevents the
        ~QThread-while-running fatal abort. Called from both done() (every
        accept/reject path) and closeEvent (window X)."""
        for attr in ("_worker", "_cworker", "_aworker"):
            w = getattr(self, attr, None)
            if w is None:
                continue
            setattr(self, attr, None)
            try:
                w.stop_safely()
            except Exception:
                pass

    def done(self, result):
        # done() is the single funnel both accept() and reject() pass through,
        # so overriding it here covers every close path — Cancel/Esc/X (reject),
        # a confirmed cover pick (accept, two call sites), and any programmatic
        # close — with one teardown, no duplicated guards.
        self._teardown_workers()
        super().done(result)

    def closeEvent(self, event):
        # Window-manager close (X) routes through closeEvent, which Qt then
        # turns into a reject()/done() — but tear down here too so the workers
        # are stopped even if a subclass/event-filter path reaches closeEvent
        # without going through done(). _teardown_workers() is idempotent
        # (nulls each attr as it goes), so running it twice is harmless.
        self._teardown_workers()
        super().closeEvent(event)


def _set_art_src(gid: int, kind: str, url: str) -> None:
    """Remember where a game's cover/hero/icon came from ('' = local/none)."""
    if kind not in ("cover", "hero", "icon") or not gid:
        return
    try:
        con = db_con()
        con.execute(f"UPDATE games SET {kind}_src=? WHERE id=?", (url or "", gid))
        con.commit()
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[warn] art source for game {gid}: {e}")


def _art_src_of(sel) -> "str | None":
    """What a choice means for *_src: the URL, '' for local/clear, None = keep."""
    if not sel:
        return None
    return sel[1] if sel[0] == "url" else ""


class _ArtRowScroll(QScrollArea):
    """Sideways-only scroll area: the plain mouse wheel moves it left/right,
    so a mouse without tilt or Shift needs nothing extra."""

    _wheel_step = 240

    def wheelEvent(self, e):
        d = e.angleDelta()
        # A tilt wheel's sideways push counts too (positive x = left).
        delta = d.y() if abs(d.y()) >= abs(d.x()) else d.x()
        if not delta:
            e.ignore()
            return
        hb = self.horizontalScrollBar()
        hb.setValue(hb.value() - round(delta / 120 * self._wheel_step))
        e.accept()


class _ArtColumn(QWidget):
    """One kind of art in the Game art window: a header (name, count, what
    Save will do) over one sideways-scrolling row of tiles. The wheel
    scrolls the row under the pointer."""

    _GAP = 10

    def __init__(self, dlg: "ArtPickerDialog", kind: str, label: str,
                 visible: int, aspect: float, width: int, wheel_tiles: int = 2):
        super().__init__()
        # Tiles sized so exactly `visible` whole ones fill the row (aspect =
        # height / width); scrolling then moves in whole tiles, so the edge
        # never cuts one in half.
        tw = (width - (visible - 1) * self._GAP) // visible
        tile = (tw, round(tw * aspect))
        self._dlg, self.kind, self._tile, self._row_w = dlg, kind, tile, width
        self.setFixedWidth(width)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        hr = QHBoxLayout()
        hr.setSpacing(8)
        # Normal text colour for the name (not the muted section grey) so it
        # reads at a glance; count and state stay muted but full size.
        t = QLabel(label)
        t.setStyleSheet("font-size: 15px; font-weight: 600; background: transparent;")
        self.count_lbl = QLabel("")
        self.count_lbl.setObjectName("dialogMuted")
        self.count_lbl.setStyleSheet("font-size: 14px;")
        self.state_lbl = QLabel("")
        self.state_lbl.setObjectName("dialogMuted")
        self.state_lbl.setStyleSheet("font-size: 14px;")
        hr.addWidget(t)
        hr.addWidget(self.count_lbl)
        hr.addStretch(1)
        hr.addWidget(self.state_lbl)
        hr.setContentsMargins(0, 4, 0, 0)
        v.addLayout(hr)
        self.scroll = _ArtRowScroll()
        self._step = tile[0] + self._GAP
        self.scroll._wheel_step = wheel_tiles * self._step
        self.scroll.setFixedWidth(visible * tile[0] + (visible - 1) * self._GAP)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        body = QWidget()
        body.setObjectName("transparentBg")
        self.grid = QGridLayout(body)
        self.grid.setContentsMargins(0, 0, 0, 6)     # gap above the bar
        self.grid.setHorizontalSpacing(self._GAP)
        self.grid.setVerticalSpacing(0)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.scroll.setWidget(body)
        # Room for the row and its scrollbar, kept whether or not the bar
        # shows, so the three rows stay put as results come and go.
        # A thin bar under the row, no arrows: it shows where you are; the
        # wheel does the moving.
        self.scroll.horizontalScrollBar().setStyleSheet(
            "QScrollBar:horizontal { height: 6px; margin: 0; border: none; background: transparent; }"
            f"QScrollBar::handle:horizontal {{ background: {_t('#3e3e45', '#c4c4cc')};"
            " border-radius: 3px; min-width: 40px; }"
            f"QScrollBar::handle:horizontal:hover {{ background: {_t('#55555d', '#a6a6ae')}; }}"
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal"
            " { width: 0; height: 0; border: none; background: none; }"
            f"QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal"
            f" {{ background: {_t('#202024', '#e6e6ea')}; border-radius: 3px; }}")
        self.scroll.setFixedHeight(tile[1] + 6 + 6)
        v.addWidget(self.scroll)
        hb = self.scroll.horizontalScrollBar()
        hb.valueChanged.connect(self._on_scrolled)
        # A dragged bar lands on a whole tile when let go.
        hb.sliderReleased.connect(lambda: hb.setValue(round(hb.value() / self._step) * self._step))
        self.urls = []

    def set_state(self, text: str, changed: bool):
        """What Save will do for this kind; accent-coloured when it changes."""
        self.state_lbl.setText(text)
        if changed:
            app = QApplication.instance()
            acc = (app.property("nagoAccent") or "#6366f1") if app else "#6366f1"
            self.state_lbl.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {acc};")
        else:
            self.state_lbl.setStyleSheet("font-size: 14px;")

    def clear(self, message: str = ""):
        while self.grid.count():
            it = self.grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._thumbs = []
        self.urls = []
        self.count_lbl.setText("")
        try:
            self.scroll.horizontalScrollBar().setValue(0)
        except RuntimeError:
            pass
        if message:
            # A pick kept from elsewhere stays in view beside the message.
            col0 = 0
            if self._dlg._pinned_item(self.kind, []):
                sel = self._dlg._sel.get(self.kind)
                self.fill([], sel[1] if sel and sel[0] == "url" else "")
                col0 = 1
            m = QLabel(message)
            m.setObjectName("dialogMuted")
            m.setWordWrap(True)
            # A set width lets the label size its height to every wrapped
            # line; left alone it got one line and clipped the rest.
            m.setFixedWidth(max(80, self._row_w - 8 - col0 * self._step))
            m.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            self.grid.addWidget(m, 0, col0)

    def fill(self, items: list, selected_url: str = ""):
        """items: [{url, thumb, width, height, tip?}] in display order. The
        tile matching the game's current picture is marked "Current"."""
        cur_src = self._dlg._src.get(self.kind, "")
        self.clear()
        self._thumbs = []
        self._items = list(items)
        self.urls = [it["url"] for it in items]
        self.count_lbl.setText(str(len(items)) if items else "")
        # Your pick from an earlier search or source, pinned first so what
        # Save will apply is always in view.
        pin = self._dlg._pinned_item(self.kind, self.urls)
        shown = ([dict(pin, _pinned=True)] if pin else []) + list(items)
        for i, it in enumerate(shown):
            th = CoverThumb(it.get("thumb") or it["url"], it["url"],
                            it.get("width", 0), it.get("height", 0), size=self._tile,
                            lazy=True)
            is_cur = bool(cur_src and it["url"] == cur_src)
            if it.get("_pinned"):
                th.set_picked_tag()
            elif is_cur:
                th.set_current(True)
            # Details go under the large preview instead of a tooltip.
            bits = ([f"Picked · {it.get('_src', '')}".rstrip(" ·")] if it.get("_pinned") else []) + \
                   (["Current"] if is_cur else []) + \
                   ([it["tip"]] if it.get("tip") else
                    ([f"{it['width']}×{it['height']}"] if it.get("width") and it.get("height") else []) +
                    ([str(it["style"]).replace("_", " ").title()] if it.get("style") else []))
            th.enable_preview(self.kind, "  ·  ".join(bits), self)
            th.selected.connect(lambda u, k=self.kind: self._dlg._choose(k, ("url", u)))
            if it["url"] == selected_url:
                th.set_selected(True)
            self.grid.addWidget(th, 0, i)
            self._thumbs.append(th)
        QTimer.singleShot(0, self.load_visible)

    def refill(self):
        """Redraw with the same results (a pin came or went), keeping the
        scroll place."""
        hb = self.scroll.horizontalScrollBar()
        had_pin = any(getattr(t, "_mark_text", "") == "Picked" for t in getattr(self, "_thumbs", []))
        pos = hb.value()
        sel = self._dlg._sel.get(self.kind)
        self.fill(getattr(self, "_items", []), sel[1] if sel and sel[0] == "url" else "")
        has_pin = any(getattr(t, "_mark_text", "") == "Picked" for t in self._thumbs)
        pos += (has_pin - had_pin) * self._step
        QTimer.singleShot(0, lambda: hb.setValue(max(0, pos)))

    def has_pin(self) -> bool:
        return any(getattr(t, "_mark_text", "") == "Picked" for t in getattr(self, "_thumbs", []))

    def _on_scrolled(self, _v):
        self._scrolled_at = time.monotonic()
        self.load_visible()
        _ArtPreview.hide_any()

    def load_visible(self):
        """Ask for the tiles in view plus two to the right; the rest wait
        until scrolled to. Cached ones fill in at once."""
        # Positions come from each tile's place in the row, not its geometry:
        # right after a fill Qt hasn't laid them out yet.
        try:
            if not self.isVisible():
                return
            left = self.scroll.horizontalScrollBar().value()
            view_w = self.scroll.viewport().width()
        except RuntimeError:
            return
        step = self._tile[0] + self._GAP
        right = left + view_w + 2 * step          # two tiles ahead
        for i, w in enumerate(getattr(self, "_thumbs", [])):
            try:
                if w._requested:
                    continue
            except RuntimeError:
                continue
            x = i * step
            if x + self._tile[0] >= left and x <= right:
                w.request()

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self.load_visible)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.load_visible()

    def mark(self, url: str):
        for i in range(self.grid.count()):
            w = self.grid.itemAt(i).widget()
            if isinstance(w, CoverThumb):
                w.set_selected(w.full_url == url)


class _ArtGameBox(NAGOComboBox):
    """The Game art window's one box: type a name and search; afterwards it
    shows the matched game, and its list holds the other matches."""

    search_requested = pyqtSignal()

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setCompleter(None)          # no inline guessing while typing a new name
        le = self.lineEdit()
        # The box draws the frame; the text field inside stays invisible.
        le.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0; margin: 0; }")
        le.setPlaceholderText("Game name")
        le.setText(text)

    def _on_item_selected(self, row: int):
        if self.itemData(row) is None:
            return
        if row == self.currentIndex():
            # Same game again: no reload, but undo any typing over its name.
            self.setEditText(self.itemText(row))
            return
        self.setCurrentIndex(row)

    def keyPressEvent(self, e):
        # Enter searches — exactly once, and nothing else. Every Enter ends
        # up here: with focus on the box Qt delivers it to the box, and the
        # inner text field passes it up after handling it. Searching from
        # here (not the field's returnPressed) covers both; accepting stops
        # the dialog's default button firing as well.
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            e.accept()
            _pop = self._live_popup()
            if _pop is None or not _pop.isVisible():     # list open: it owns Enter
                self.search_requested.emit()
            return
        super().keyPressEvent(e)

    def clear_results(self):
        """Drop the matches but keep what's typed."""
        txt = self.currentText()
        self.blockSignals(True)
        self.clear()
        self.setEditText(txt)
        self.blockSignals(False)


class ArtPickerDialog(_NAGODialog):
    """Cover, hero and icon in one window: search once, pick in three
    sideways rows, one Save. Replaces the three separate pickers.

    current: {"cover": path, "hero": path, "icon": path} of what the game has
    now. A column whose kind the game has nothing for gets its first result
    picked for you; one that has art keeps it unless you click another.

    After exec(): choice() → {kind: None (keep) | ("url", u) | ("local", p)
    | ("clear",)}."""

    KINDS = ("hero", "cover", "icon")      # also the order on screen
    _NOUN = {"cover": "Cover", "hero": "Hero", "icon": "Icon"}
    _ROW_W = 760            # rows' width; with the 24 px margins, an 808 px window
    SOURCE_SGDB, SOURCE_VNDB = "sgdb", "vndb"
    _VNDB_COVER = ("cover", "pkgfront", "dig", "pkgback", "pkgcontent", "pkgside",
                   "pkgmed", "screenshot")
    _VNDB_HERO = ("screenshot", "pkgcontent", "dig", "pkgback", "cover", "pkgfront",
                  "pkgside", "pkgmed")

    def __init__(self, api_key: str, game_name: str, current: dict, parent=None,
                 current_src: "dict | None" = None, icons: bool = True,
                 only: "tuple | None" = None):
        super().__init__(parent)
        self.api_key = api_key
        # icons=False (Utilities): no Icons row, no icon fetch, no icon items
        # in More. Icons only show in History, which Utilities never reach.
        self._icons = bool(icons)
        # only=("icon",): just those rows (History's Change icon). The rest are
        # neither shown, fetched nor auto-picked.
        self._shown = tuple(k for k in self.KINDS
                            if (only is None or k in only) and (k != "icon" or self._icons))
        self.game_name = game_name
        self._current = {k: (current or {}).get(k) or "" for k in self.KINDS}
        # Source URL of each current picture (only for art that still exists).
        self._src = {k: ((current_src or {}).get(k) or "") if self._current[k] else ""
                     for k in self.KINDS}
        self._sel = {k: None for k in self.KINDS}
        self._sel_auto = {k: False for k in self.KINDS}
        self._declined = {k: False for k in self.KINDS}   # "No change" chosen: no auto-pick
        for k in self.KINDS:
            if k not in self._shown:
                self._declined[k] = True                # never auto-picked either
        self._sel_meta = {k: None for k in self.KINDS}    # picked tile's item + source
        self._source = self.SOURCE_SGDB
        self._has_api_key = bool(api_key.strip())
        self._search_gen = 0
        self._sgdb_results = []
        self._vndb_covers = []
        self._workers = set()
        self._started = False
        self.setWindowTitle(self._title())
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._build()
        for k in self.KINDS:
            self._refresh_state(k)

    # ── layout ──────────────────────────────────────────────────────────────
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(24, 22, 24, 22)
        lay.setSpacing(12)
        title = QLabel(self._title())
        title.setObjectName("dlgTitle")
        lay.addWidget(title)
        # One row: source, the name box (also the list of matches), Search.
        row = QHBoxLayout()
        row.setSpacing(8)
        self.game_combo = _ArtGameBox(self.game_name)
        self.game_combo.currentIndexChanged.connect(self._on_game_selected)
        self.search_input = self.game_combo.lineEdit()
        self.game_combo.search_requested.connect(lambda: self._do_search(self.search_input.text()))
        seg = NAGOChoiceBar(("SGDB", "VNDB"), height=24)   # 32 tall, like the box beside it
        seg.setFixedWidth(170)
        self._src_bar = seg
        self._btn_sgdb, self._btn_vndb = seg.button(0), seg.button(1)
        seg.changed.connect(lambda k: self._set_source(
            self.SOURCE_SGDB if k == 0 else self.SOURCE_VNDB))
        row.addWidget(seg)
        row.addWidget(self.game_combo, 1)
        sb = QPushButton("Search")
        sb.setObjectName("primary")
        sb.clicked.connect(lambda: self._do_search(self.search_input.text()))
        row.addWidget(sb)
        lay.addLayout(row)
        # One sideways row per kind. The wheel moves two covers, one hero or
        # five icons per notch.
        # Whole tiles per row: 6 covers, 2 heroes, 13 icons. Heroes are
        # SGDB's 1920×620 (≈3.1:1).
        row_w = self._ROW_W
        self.col = {
            "cover": _ArtColumn(self, "cover", "Covers", 6, 1.5, row_w, 2),
            "hero":  _ArtColumn(self, "hero", "Heroes", 2, 620 / 1920, row_w, 1),
            "icon":  _ArtColumn(self, "icon", "Icons", 13, 1.0, row_w, 5),
        }
        for k in self._kinds_shown():
            lay.addSpacing(4)
            lay.addWidget(self.col[k])
        for k in self.KINDS:
            if k not in self._shown:
                self.col[k].hide()
        lay.addStretch(1)
        lay.addSpacing(6)
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.more_btn = QPushButton("  More")
        self.more_btn.setIcon(ph_icon("dots-three", 22))
        self.more_btn.setObjectName("secondary")
        self.more_btn.setToolTip(tips.ART_MORE)
        self.more_btn.clicked.connect(lambda: self._art_menu(self.more_btn))
        foot.addWidget(self.more_btn)
        foot.addSpacing(6)
        # One line for both: what Save will do, or (with nothing picked yet)
        # what the search is up to. Elides instead of widening the window.
        self._status = ""
        self.summary_lbl = _ElideLabel("")
        self.summary_lbl.setObjectName("selectionStatus")
        foot.addWidget(self.summary_lbl, 1)
        cancel = QPushButton("  Cancel")
        cancel.setIcon(ph_icon("x", 22))
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        self.save_btn = QPushButton("  Save")
        self.save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self.accept)
        foot.addWidget(cancel)
        foot.addWidget(self.save_btn)
        lay.addLayout(foot)
        self.setMinimumSize(self.sizeHint())

    def showEvent(self, e):
        super().showEvent(e)
        if not self._started:
            self._started = True
            if self.game_name.strip():
                self._do_search(self.game_name)
            else:
                self._set_status("Type the game's name and press Search.")
                self.search_input.setFocus()

    # ── selection ───────────────────────────────────────────────────────────
    def choice(self) -> dict:
        return dict(self._sel)

    def _choose(self, kind: str, sel, auto: bool = False):
        # Clicking the tile you already have is no change: nothing to download.
        if sel and sel[0] == "url" and self._src.get(kind) and sel[1] == self._src[kind]:
            sel, auto = None, False
        # Clicking the picked tile again unpicks it: this row goes back to no
        # change, and stops being auto-picked.
        elif not auto and sel and sel[0] == "url" and self._sel.get(kind) == sel:
            sel = None
            self._declined[kind] = True
        if sel and sel[0] == "url":
            if not (self._sel_meta[kind] and self._sel_meta[kind].get("url") == sel[1]):
                it = next((x for x in getattr(self.col[kind], "_items", [])
                           if x.get("url") == sel[1]), None)
                self._sel_meta[kind] = dict(it or {"url": sel[1], "thumb": sel[1]},
                                            _src="VNDB" if self._source == self.SOURCE_VNDB else "SGDB")
        else:
            self._sel_meta[kind] = None
        self._sel[kind] = sel
        self._sel_auto[kind] = auto
        col = self.col[kind]
        url = sel[1] if sel and sel[0] == "url" else ""
        # A pin shows only while the pick isn't in the results on screen.
        if col.has_pin() != bool(self._pinned_item(kind, col.urls)):
            col.refill()
        else:
            col.mark(url)
        self._refresh_state(kind)

    def _pinned_item(self, kind: str, urls: list):
        """The picked tile to pin in a row, if the pick came from an earlier
        search or the other source (not in `urls`). Auto-picks never pin."""
        s, meta = self._sel.get(kind), self._sel_meta.get(kind)
        if not s or s[0] != "url" or self._sel_auto.get(kind) or not meta:
            return None
        return None if s[1] in urls else meta

    def _refresh_state(self, kind: str):
        s = self._sel[kind]
        if s is None:
            txt = "Current" if self._current[kind] else "None"
        elif s[0] == "url":
            src = (self._sel_meta.get(kind) or {}).get("_src", "")
            txt = f"New \u00b7 {src}" if src else "New"
        elif s[0] == "local":
            txt = "Local file"
        else:
            txt = "Remove"
        self.col[kind].set_state(txt, s is not None)
        self._update_footer()

    def _set_status(self, text: str):
        """Search progress and problems. Shown in the footer while nothing is
        picked; a pick's "Saving: …" takes the line over."""
        self._status = text
        self._update_footer()

    def _update_footer(self):
        changes = [self._NOUN[k] for k in self.KINDS if self._sel[k] is not None]
        if changes:
            txt = "Saving: " + ", ".join(changes)
        else:
            txt = self._status or "No changes"
        self.summary_lbl.setText(txt)
        self.save_btn.setEnabled(bool(changes))

    def _auto_pick(self, kind: str):
        """First result, for a kind the game has no art for — and only while
        the pick is still ours to make (not one the user chose)."""
        if self._current[kind] or self._declined[kind]:
            return
        if self._sel[kind] is not None and not self._sel_auto[kind]:
            return
        urls = self.col[kind].urls
        if urls:
            self._choose(kind, ("url", urls[0]), auto=True)
        elif self._sel_auto[kind]:
            self._choose(kind, None)

    def _kinds_shown(self) -> tuple:
        return self._shown

    def _title(self) -> str:
        return self._NOUN[self._shown[0]] if len(self._shown) == 1 else "Game Art"

    def _art_menu(self, anchor: QWidget):
        """The window's one menu: browse for a file per kind, and remove the
        art the game has (each Remove turns into Keep once chosen)."""
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        _MenuHoverSync(menu)
        acts = {}
        for k in self._kinds_shown():
            a_, _ = _make_menu_row(menu, "folder-open", f"Browse for {self._NOUN[k].lower()}\u2026")
            menu.addAction(a_)
            acts[a_] = ("browse", k)
        removable = [k for k in self._kinds_shown() if self._current[k]]
        if removable:
            menu.addSeparator()
        for k in removable:
            noun = self._NOUN[k].lower()
            marked = self._sel[k] == ("clear",)
            a_, _ = _make_menu_row(menu, "arrows-counter-clockwise" if marked else "trash",
                                   f"Keep {noun}" if marked else f"Remove {noun}")
            menu.addAction(a_)
            acts[a_] = ("keep" if marked else "clear", k)
        # Opens upward: the button sits at the bottom of the window.
        menu.adjustSize()
        a = menu.exec(anchor.mapToGlobal(QPoint(0, -menu.sizeHint().height() - 4)))
        if a is None or a not in acts:
            return
        what, k = acts[a]
        if what == "browse":
            cfg = load_config()
            start = cfg.get("last_cover_dir", "") or cfg.get("last_browse_dir", "") or str(Path.home())
            path, _ = QFileDialog.getOpenFileName(
                self, f"Select {self._NOUN[k]} Image", start,
                "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.ico)")
            if path:
                merge_save_config({"last_cover_dir": str(Path(path).parent)})
                self._choose(k, ("local", path))
        elif what == "clear":
            self._choose(k, ("clear",))
        else:
            self._declined[k] = True
            self._choose(k, None)

    # ── searching ───────────────────────────────────────────────────────────
    def _set_source(self, source: str):
        self._source = source
        self._src_bar.setCurrent(0 if source == self.SOURCE_SGDB else 1)
        self._do_search(self.search_input.text())

    def _start(self, w):
        self._workers.add(w)
        w.finished.connect(lambda w=w: self._workers.discard(w))
        w.finished.connect(w.deleteLater)
        return w

    def _do_search(self, query: str):
        if not query.strip():
            return
        self._search_gen += 1
        gen = self._search_gen
        # Kept aside: filling the box with matches changes its text.
        self._query = query
        self.game_combo.clear_results()
        for k in self.KINDS:
            self.col[k].clear()
            if self._sel_auto[k]:
                self._choose(k, None)
        if self._source == self.SOURCE_VNDB:
            self._set_status("Searching VNDB…")
            w = self._start(VNDBWorker(query))
            w.results_ready.connect(lambda covers, g=gen: self._on_vndb_results(covers, g))
            w.error.connect(lambda e, g=gen: self._search_failed("VNDB", e, g))
            w.start()
        else:
            if not self._has_api_key:
                self._set_status("No SteamGridDB API key — add one in Settings, "
                                        "or use VNDB / a local file (More).")
                return
            self._set_status("Searching SteamGridDB…")
            w = self._start(SGDBWorker(self.api_key))
            w.results_ready.connect(lambda r, g=gen: self._on_sgdb_results(r, g))
            w.error.connect(lambda e, g=gen: self._search_failed("SteamGridDB", e, g))
            w.search_game(query)

    def _search_failed(self, where: str, err, gen):
        if gen != self._search_gen:
            return
        _NAGOLog.session(f"[art] {where} search failed: {err}")
        self._set_status("Invalid SteamGridDB key — check Settings." if "API key" in str(err)
                                else f"{where} search failed — check your connection.")

    @staticmethod
    def _best_match(titles: list, query: str) -> int:
        q = query.strip().lower()
        prefix = -1
        for i, t in enumerate(titles):
            t = (t or "").strip().lower()
            if t == q:
                return i
            if prefix < 0 and q and t.startswith(q):
                prefix = i
        return max(prefix, 0)

    def _on_sgdb_results(self, results, gen):
        if gen != self._search_gen:
            return
        self._sgdb_results = results
        if not results:
            self._set_status("No games found on SteamGridDB.")
            return
        self.game_combo.blockSignals(True)
        for g in results:
            self.game_combo.addItem(g.get("name", ""), userData=g.get("id"))
        self.game_combo.blockSignals(False)
        best = self._best_match([g.get("name") for g in results],
                                getattr(self, "_query", "") or self.search_input.text())
        self._set_status("")
        self.game_combo.setCurrentIndex(best)
        if best == 0:
            self._on_game_selected(0)

    def _on_vndb_results(self, covers, gen):
        if gen != self._search_gen:
            return
        self._vndb_covers = covers
        if not covers:
            self._set_status("No results on VNDB.")
            return
        self.game_combo.blockSignals(True)
        for i, c in enumerate(covers):
            self.game_combo.addItem(c.get("title", f"Result {i + 1}"), userData=i)
        self.game_combo.blockSignals(False)
        best = self._best_match([c.get("title") for c in covers],
                                getattr(self, "_query", "") or self.search_input.text())
        self.game_combo.setCurrentIndex(best)
        if best == 0:
            self._on_game_selected(0)

    def _on_game_selected(self, idx):
        if idx < 0:
            return
        self._search_gen += 1
        gen = self._search_gen
        for k in self.KINDS:
            self.col[k].clear("Loading…")
        if self._source == self.SOURCE_VNDB:
            self._show_vndb(idx, gen)
            return
        if idx >= len(self._sgdb_results):
            return
        sgid = self._sgdb_results[idx].get("id")
        if not sgid:
            return
        self._set_status("")
        for kind, fetch in (("cover", "fetch_covers"), ("hero", "fetch_heroes"),
                            ("icon", "fetch_icons")):
            if kind not in self._kinds_shown():
                continue                        # no request for a hidden row
            w = self._start(SGDBWorker(self.api_key))
            w.covers_ready.connect(lambda items, k=kind, g=gen: self._on_sgdb_art(k, items, g))
            w.error.connect(lambda e, k=kind, g=gen: self._on_art_error(k, e, g))
            getattr(w, fetch)(sgid)

    def _on_art_error(self, kind, err, gen):
        """A fetch failed. Ignored if a newer search or game has replaced it;
        otherwise a short note in the column, details in the session log."""
        if gen != self._search_gen:
            return
        _NAGOLog.session(f"[art] {kind} fetch failed: {err}")
        msg = ("Invalid SteamGridDB key — check Settings." if "API key" in str(err)
               else f"Couldn't load {self._NOUN[kind].lower()}s — check your connection.")
        self.col[kind].clear(msg)
        self._auto_pick(kind)

    def _on_sgdb_art(self, kind, items, gen):
        if gen != self._search_gen:
            return
        sel = self._sel[kind]
        if not items:
            self.col[kind].clear(f"No {self._NOUN[kind].lower()}s on SteamGridDB.")
        else:
            self.col[kind].fill(items, sel[1] if sel and sel[0] == "url" else "")
        self._auto_pick(kind)

    def _show_vndb(self, idx, gen):
        if idx >= len(self._vndb_covers):
            return
        c = self._vndb_covers[idx]
        self.col["icon"].clear("VNDB has no icons. Switch to SGDB, or More › Browse for icon.")
        art = [{"url": c["url"], "thumb": c["url"], "width": c.get("width", 0),
                "height": c.get("height", 0), "kind": "cover"}]
        self._render_vndb(art)
        vid = c.get("id")
        if not vid:
            return
        self._set_status("Fetching more VNDB art…")
        w = self._start(VNDBArtWorker(vid))

        def _got(more, g=gen, base=art):
            if g != self._search_gen:
                return
            known = {a["url"] for a in base}
            self._render_vndb(base + [a for a in more if a["url"] not in known])
            self._set_status("")
        w.results_ready.connect(_got)
        w.error.connect(lambda e, g=gen: self._search_failed("VNDB", e, g))
        w.start()

    def _render_vndb(self, art: list):
        label = CoverPickerDialog._VNDB_KIND_LABEL
        for kind, order in (("cover", self._VNDB_COVER), ("hero", self._VNDB_HERO)):
            items = sorted((a for a in art if a.get("kind") in order),
                           key=lambda a: order.index(a["kind"]))
            # Hero tiles are wide: VNDB's small thumbnails upscale blurry.
            rows = [{"url": a["url"], "thumb": a["url"] if kind == "hero" else a.get("thumb", a["url"]),
                     "width": a.get("width", 0), "height": a.get("height", 0),
                     "tip": f"{label.get(a['kind'], a['kind'])} · "
                            f"{a.get('width', 0)}×{a.get('height', 0)}"} for a in items]
            sel = self._sel[kind]
            self.col[kind].fill(rows, sel[1] if sel and sel[0] == "url" else "")
            self._auto_pick(kind)

    # ── teardown ────────────────────────────────────────────────────────────
    def _teardown_workers(self):
        for w in list(self._workers):
            self._workers.discard(w)
            try:
                w.stop_safely()
            except Exception:
                pass

    def done(self, result):
        self._teardown_workers()
        _ArtPreview.detach()
        super().done(result)

    def closeEvent(self, event):
        self._teardown_workers()
        _ArtPreview.detach()
        super().closeEvent(event)


class _ArtPreview(QWidget):
    """Large preview of one art tile, shown after resting on it in the Game
    art window. Looks like NAGO's tooltips. Only ever shows the full image:
    its download starts as soon as the pointer settles on a tile (prefetch),
    so it's usually ready when the preview opens; if not, the box opens at
    the image's size with "Loading…" — never a stretched, blurry thumbnail.
    Full images are cached with the thumbnails, so a second look is instant."""

    _inst = None
    _inflight: dict = {}      # preview key → loader, shared by every instance
    _MAX_PREFETCH = 3         # hover downloads at once (the shown one may add one)
    BOX = {"cover": (300, 450), "hero": (640, 260), "icon": (256, 256)}

    @classmethod
    def _alive(cls):
        from PyQt6 import sip as _sip
        inst = cls._inst
        if inst is not None and _sip.isdeleted(inst):
            cls._inst = inst = None
        return inst

    @classmethod
    def get(cls) -> "_ArtPreview":
        # Rebuilt if Qt deleted it (it rides on the art window to stay above
        # it; a stale one used to throw on every scroll and stop tiles loading).
        if cls._alive() is None:
            cls._inst = _ArtPreview()
        return cls._inst

    @classmethod
    def hide_any(cls, tile=None):
        inst = cls._alive()
        if inst is not None:
            inst.hide_for(tile)

    @classmethod
    def detach(cls):
        """Hide and unhook from the closing art window, so Qt doesn't delete
        it along with that window."""
        inst = cls._alive()
        if inst is None:
            return
        inst.hide_for()
        try:
            inst.setParent(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
            inst.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            inst.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        except RuntimeError:
            cls._inst = None

    def __init__(self):
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 9)
        lay.setSpacing(7)
        self._img = QLabel()
        self._img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cap = QLabel()
        self._cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._img)
        lay.addWidget(self._cap)
        self._owner = None
        self._showing = None      # key of the image the box is waiting for / shows

    def paintEvent(self, ev):
        _tk = LIGHT_TOKENS if _current_theme() == "light" else DARK_TOKENS
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(_tk["__T_BORDER__"]), 1))
        p.setBrush(QBrush(QColor(_tk["__T_TOOLTIP_BG__"])))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)

    @classmethod
    def _box_size(cls, kind: str, iw: float, ih: float) -> tuple:
        """The image's size once fitted to the kind's box."""
        bw, bh = cls.BOX.get(kind, (300, 450))
        if iw <= 0 or ih <= 0:
            return bw, bh
        k = min(bw / iw, bh / ih)
        return max(1, round(iw * k)), max(1, round(ih * k))

    @staticmethod
    def _dpr() -> float:
        app = QApplication.instance()
        return float(app.devicePixelRatio()) if app else 1.0

    @classmethod
    def _fit(cls, px: QPixmap, kind: str) -> QPixmap:
        """Scale to fit the kind's box, sharp at the screen's pixel ratio."""
        bw, bh = cls.BOX.get(kind, (300, 450))
        dpr = cls._dpr() or 1.0
        src_dpr = px.devicePixelRatio() or 1.0
        lw, lh = px.width() / src_dpr, px.height() / src_dpr
        if lw <= 0 or lh <= 0:
            return px
        k = min(bw / lw, bh / lh)
        tw, th = max(1, round(lw * k)), max(1, round(lh * k))
        out = px.scaled(round(tw * dpr), round(th * dpr),
                        Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)
        out.setDevicePixelRatio(dpr)
        return out

    @classmethod
    def prefetch(cls, url: str, kind: str, force: bool = False):
        """Start downloading a tile's full image (no-op if cached or already
        coming). Hover prefetches are capped; the preview being shown isn't."""
        key = ("preview", url, kind)
        if not url or key in cls._inflight or CoverThumb._cache_get(key) is not None:
            return
        if not force and len(cls._inflight) >= cls._MAX_PREFETCH:
            return
        w = _ThumbLoader(url)
        cls._inflight[key] = w
        w.loaded.connect(lambda px, k=key: cls._arrived(k, px))
        w.failed.connect(lambda k=key: cls._missing(k))
        w.finished.connect(lambda k=key: cls._inflight.pop(k, None))
        w.finished.connect(w.deleteLater)
        w.start()

    @classmethod
    def _arrived(cls, key, px: QPixmap):
        # Kept preview-sized: the full image decoded is several MB.
        small = cls._fit(px, key[2])
        CoverThumb._cache_put(key, small)
        inst = cls._alive()
        if inst is not None and inst._showing == key and inst.isVisible():
            inst._display(small)

    @classmethod
    def _missing(cls, key):
        inst = cls._alive()
        if inst is not None and inst._showing == key and inst.isVisible():
            inst._img.setText("Couldn\u2019t load")

    def show_for(self, tile: "CoverThumb", kind: str, caption: str):
        win = tile.window()
        if self.parent() is not win:
            self.setParent(win, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._owner = tile
        key = ("preview", tile.full_url, kind)
        self._showing = key
        _tk = LIGHT_TOKENS if _current_theme() == "light" else DARK_TOKENS
        self._cap.setStyleSheet(f"color: {_tk['__T_TEXT3__']}; font-size: 12px; background: transparent;")
        self._img.setStyleSheet(f"color: {_tk['__T_TEXT3__']}; font-size: 12px; background: transparent;")
        self._cap.setText(caption)
        self._cap.setVisible(bool(caption))
        cached = CoverThumb._cache_get(key)
        if cached is not None:
            self._display(cached, place=False)
        else:
            # The box at the image's own shape, waiting for it.
            iw, ih = tile.img_w, tile.img_h
            if iw <= 0 or ih <= 0:
                iw, ih = tile._tw_, tile._th_
            self._img.setPixmap(QPixmap())
            self._img.setFixedSize(*self._box_size(kind, iw, ih))
            self._img.setText("Loading\u2026")
            self.prefetch(tile.full_url, kind, force=True)
        self.adjustSize()
        self._place()
        self.show()
        self.raise_()

    def _display(self, px: QPixmap, place: bool = True):
        self._img.setMinimumSize(0, 0)
        self._img.setMaximumSize(16777215, 16777215)
        self._img.setText("")
        self._img.setPixmap(px)
        if place:
            self.adjustSize()
            self._place()

    def _place(self):
        """Beside the pointer, kept on the screen it's on."""
        pos = QCursor.pos()
        scr = QApplication.screenAt(pos) or QApplication.primaryScreen()
        ag = scr.availableGeometry() if scr else QRect(0, 0, 1920, 1080)
        x, y = pos.x() + 18, pos.y() + 18
        if x + self.width() > ag.right():
            x = pos.x() - 18 - self.width()
        if y + self.height() > ag.bottom():
            y = ag.bottom() - self.height() - 4
        self.move(max(ag.left() + 4, x), max(ag.top() + 4, y))

    def hide_for(self, tile=None):
        if tile is None or tile is self._owner:
            self._showing = None
            self._owner = None
            self.hide()


class CoverThumb(QLabel):
    selected = pyqtSignal(str)

    # Finished tiles, kept while NAGO runs (never on disk): reopening the art
    # window for the same game shows them with no download. Keyed by URL,
    # tile size and pixel ratio; shared by every game, oldest dropped once the
    # tiles add up to _PX_BYTES (~16 games' first screens).
    _px_cache: "collections.OrderedDict" = collections.OrderedDict()
    _PX_BYTES = 32 * 1024 * 1024
    _px_used = 0

    def __init__(self, thumb_url: str, full_url: str, img_w: int = 0, img_h: int = 0,
                 parent=None, size: tuple = (140, 200), lazy: bool = False):
        super().__init__(parent)
        self.full_url = full_url
        self.img_w = img_w
        self.img_h = img_h
        self._selected = False
        self._hover    = False
        self._tw_, self._th_ = size
        self._url = thumb_url
        self._requested = False
        self._tw = None
        self.setFixedSize(self._tw_, self._th_)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_border()
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        if lazy:
            # Waits for request(): the art window asks only for tiles on
            # screen (plus a row ahead), so off-screen art is never fetched.
            self.setText("\u2026")
        else:
            self._load_thumb(thumb_url)

    @classmethod
    def _cache_get(cls, key):
        px = cls._px_cache.get(key)
        if px is not None:
            cls._px_cache.move_to_end(key)
        return px

    @classmethod
    def _cache_put(cls, key, px):
        old = cls._px_cache.pop(key, None)
        if old is not None:
            cls._px_used -= old.width() * old.height() * 4
        cls._px_cache[key] = px
        cls._px_used += px.width() * px.height() * 4
        while cls._px_used > cls._PX_BYTES and len(cls._px_cache) > 1:
            _k, ev = cls._px_cache.popitem(last=False)
            cls._px_used -= ev.width() * ev.height() * 4

    def enable_preview(self, kind: str, caption: str, column):
        """Art window tiles: rest on one for _PREVIEW_MS to see it large."""
        self._pv_kind, self._pv_caption, self._pv_col = kind, caption, column
        self._pv_timer = QTimer(self)
        self._pv_timer.setSingleShot(True)
        self._pv_timer.setInterval(self._PREVIEW_MS)
        self._pv_timer.timeout.connect(self._show_preview)
        # Resting briefly starts the full image's download, so the preview
        # usually opens sharp; brushing past doesn't.
        self._pf_timer = QTimer(self)
        self._pf_timer.setSingleShot(True)
        self._pf_timer.setInterval(self._PREFETCH_MS)
        self._pf_timer.timeout.connect(self._prefetch_full)

    _PREVIEW_MS = 700
    _PREFETCH_MS = 150

    def _prefetch_full(self):
        if not self._hover:
            return
        col = getattr(self, "_pv_col", None)
        if col is not None and time.monotonic() - getattr(col, "_scrolled_at", 0) < 0.35:
            self._pf_timer.start()
            return
        _ArtPreview.prefetch(self.full_url, self._pv_kind)

    def _show_preview(self):
        if not self._hover:
            return
        col = getattr(self, "_pv_col", None)
        # Mid-scroll? Wait until the wheel settles.
        if col is not None and time.monotonic() - getattr(col, "_scrolled_at", 0) < 0.35:
            self._pv_timer.start()
            return
        _ArtPreview.get().show_for(self, self._pv_kind, self._pv_caption)

    def request(self):
        if not self._requested:
            self._load_thumb(self._url)

    def _cache_key(self):
        return (self._url, self._tw_, self._th_, round(self.devicePixelRatioF() or 1.0, 3))

    def _accent(self) -> str:
        app = QApplication.instance()
        return (app.property("nagoAccent") or "#6366f1") if app else "#6366f1"

    def _apply_border(self):
        """Single source of truth for the border. Selected OR hover draws the
        accent; otherwise the muted default. Recomputed from state on every
        enter/leave/select, so leaving a selected thumb no longer wipes the
        selection indication (the old leaveEvent reset unconditionally)."""
        surf = _t('#2d2d32', '#f0f0f4')
        # Muted "Loading…" / "Couldn't load" text until the image arrives.
        txt = f"color: {_t('#8b8b94', '#71717a')}; font-size: 12px;"
        if self._selected or self._hover:
            self.setStyleSheet(f"background: {surf}; border-radius: 6px; {txt}"
                               f" border: 3px solid {self._accent()};")
        else:
            self.setStyleSheet(f"background: {surf}; border-radius: 6px; {txt}"
                               f" border: 2px solid {_t('#424248', '#d4d4d8')};")

    # Thumbnails load through one small queue, a few at a time. Starting a
    # thread per thumb all at once (14+ for a VN's art) got most of them
    # refused by the image server, leaving blank tiles.
    _MAX_LOADS = 4
    _queue: "collections.deque" = collections.deque()
    _active = 0

    def _load_thumb(self, url):
        self._tw = None
        self._requested = True
        px = CoverThumb._px_cache.get(self._cache_key())
        if px is not None:
            CoverThumb._px_cache.move_to_end(self._cache_key())
            self.setText("")
            self.setPixmap(px)
            return
        # Small tiles (icons) get just the ellipsis — the word won't fit.
        self.setText("Loading\u2026" if self._tw_ >= 70 else "\u2026")
        CoverThumb._queue.append((self, url))
        CoverThumb._pump()

    _last_group = None
    _served: dict = {}       # grid widget id → tick it was last served
    _tick = 0

    @classmethod
    def _next(cls):
        """Next queued tile, taking turns between grids (the art window's
        three rows): the grid that has waited longest goes next, so no
        column's tiles all go first."""
        from PyQt6 import sip as _sip
        pick, best = 0, None
        seen = set()
        for i, (t, _u) in enumerate(cls._queue):
            if i > 200:
                break
            try:
                g = None if _sip.isdeleted(t) else id(t.parentWidget())
            except RuntimeError:
                g = None
            if g in seen:
                continue
            seen.add(g)
            age = cls._served.get(g, -1)
            if best is None or age < best:
                pick, best = i, age
        cls._queue.rotate(-pick)
        item = cls._queue.popleft()
        cls._queue.rotate(pick)
        return item

    @classmethod
    def _pump(cls):
        from PyQt6 import sip as _sip
        while cls._active < cls._MAX_LOADS and cls._queue:
            thumb, url = cls._next()
            if _sip.isdeleted(thumb):
                continue                     # dialog closed / grid re-rendered
            cls._tick += 1
            cls._served[id(thumb.parentWidget())] = cls._tick
            if len(cls._served) > 64:
                cls._served.clear()
            cls._active += 1
            w = _ThumbLoader(url)
            thumb._tw = w
            w.loaded.connect(thumb._set_px)
            w.failed.connect(thumb._set_failed)
            w.finished.connect(w.deleteLater)
            w.finished.connect(cls._done)
            w.start()

    @classmethod
    def _done(cls):
        cls._active = max(0, cls._active - 1)
        cls._pump()

    def _set_failed(self):
        self.setText("Couldn\u2019t load" if self._tw_ >= 70 else "\u2014")

    def _set_px(self, px: QPixmap):
        self.setText("")
        # Scaled for the screen's pixel ratio, so tiles stay sharp at 125%.
        dpr = self.devicePixelRatioF() or 1.0
        _w, _h = round(self._tw_ * dpr), round(self._th_ * dpr)
        scaled = px.scaled(_w, _h,
                           Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                           Qt.TransformationMode.SmoothTransformation)
        x = (scaled.width()  - _w) // 2
        y = (scaled.height() - _h) // 2
        cropped = scaled.copy(x, y, _w, _h)
        cropped.setDevicePixelRatio(dpr)
        self.setPixmap(cropped)
        CoverThumb._cache_put(self._cache_key(), cropped)

    def set_selected(self, selected: bool):
        self._selected = selected
        self._apply_border()
        self.update()   # repaint the corner check badge

    def set_current(self, on: bool):
        """Marks the game's current picture: a "Current" tag (a dot on small
        tiles like icons), drawn bottom-left under the selection badge."""
        self._current_mark = on
        self._mark_text = "Current"
        self.update()

    def set_picked_tag(self):
        """A pick kept from an earlier search: tagged "Picked" (an accent dot
        on small tiles) where "Current" would go."""
        self._current_mark = True
        self._mark_text = "Picked"
        self.update()

    def mousePressEvent(self, event):
        if getattr(self, "_pv_timer", None) is not None:
            self._pv_timer.stop()
            self._pf_timer.stop()
            _ArtPreview.hide_any(self)
        self.selected.emit(self.full_url)

    def enterEvent(self, event):
        self._hover = True
        self._apply_border()
        if getattr(self, "_pv_timer", None) is not None:
            self._pv_timer.start()
            self._pf_timer.start()

    def leaveEvent(self, event):
        self._hover = False
        self._apply_border()
        if getattr(self, "_pv_timer", None) is not None:
            self._pv_timer.stop()
            self._pf_timer.stop()
            _ArtPreview.hide_any(self)

    def paintEvent(self, event):
        # QLabel paints background, stylesheet border, and the pixmap first;
        # the selection badge is drawn on top so a selected cover stays
        # unmistakable even while the cursor hovers a different thumb (which
        # also shows an accent border — only the selected one gets the check).
        super().paintEvent(event)
        if getattr(self, "_current_mark", False):
            q = QPainter(self)
            q.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.width() >= 70:
                f = QFont(self.font())
                f.setPixelSize(10)
                f.setBold(True)
                q.setFont(f)
                fm = QFontMetrics(f)
                tag = getattr(self, "_mark_text", "Current")
                tw = fm.horizontalAdvance(tag) + 12
                rr = QRectF(6, self.height() - 6 - 18, tw, 18)
                q.setPen(Qt.PenStyle.NoPen)
                q.setBrush(QColor(0, 0, 0, 170))
                q.drawRoundedRect(rr, 9, 9)
                q.setPen(QColor("#ffffff"))
                q.drawText(rr, Qt.AlignmentFlag.AlignCenter, tag)
            else:
                q.setPen(QPen(QColor(0, 0, 0, 170), 1.5))
                q.setBrush(QColor(self._accent() if getattr(self, "_mark_text", "") == "Picked"
                                  else "#ffffff"))
                q.drawEllipse(QRectF(4, self.height() - 4 - 8, 8, 8))
            q.end()
        if not self._selected:
            return
        # Badge scales down on small tiles (icons) so it doesn't hide them.
        k  = min(1.0, min(self.width(), self.height()) / 90.0)
        r  = max(6.0, 11.0 * k)
        m  = max(3.0, 7.0 * k)
        cx = self.width() - r - m
        cy = r + m
        s_ = r / 11.0
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # filled accent disc
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(self._accent())))
        p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
        # white check mark
        path = QPainterPath()
        path.moveTo(cx - 5.0 * s_, cy + 0.5 * s_)
        path.lineTo(cx - 1.5 * s_, cy + 4.0 * s_)
        path.lineTo(cx + 5.0 * s_, cy - 4.5 * s_)
        pen = QPen(QColor("#ffffff"), max(1.6, 2.2 * s_))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


class _ThumbLoader(_NAGOThread):
    _log_lifecycle = False   # spawns in bulk for every visible card — too noisy
    loaded = pyqtSignal(QPixmap)
    failed = pyqtSignal()

    def __init__(self, url):
        super().__init__()
        self.url = url

    def run(self):
        # Retries with backoff: an image server answering "too many requests"
        # (429) or a hiccup (5xx / timeout) gets three more tries instead of
        # leaving a blank tile. A non-image reply is a failure, not a crash.
        # Errno 101 (network unreachable) means a dead IPv6 route: flip the
        # process to IPv4 once and retry right away without using up a try.
        last = ""
        attempt = 0
        while attempt < 4:
            if attempt:
                time.sleep(0.6 * (2 ** (attempt - 1)))
            attempt += 1
            try:
                r = _img_session().get(self.url, timeout=(5, 15))   # connect, read: a dead host frees its slot fast
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}"
                    if r.status_code in (429, 500, 502, 503, 504):
                        continue
                    break
                # Qt reads PNG/JPEG/WebP/… itself, alpha included — much
                # quicker than a round trip through PIL for big heroes. PIL
                # (to RGBA: icons are often transparent) stays for what Qt
                # can't read, and for .ico, where PIL takes the largest size.
                qimg = QImage()
                if self.url.lower().split("?")[0].endswith(".ico") or \
                        not qimg.loadFromData(r.content):
                    img = _pil_image().open(io.BytesIO(r.content)).convert("RGBA")
                    buf = io.BytesIO()
                    img.save(buf, "PNG")
                    qimg = QImage()
                    qimg.loadFromData(buf.getvalue())
                self.loaded.emit(QPixmap.fromImage(qimg))
                return
            except Exception as e:
                last = str(e)
                if _is_net_unreachable(e) and _force_ipv4(self.url.split("/")[2]
                                                          if "//" in self.url else ""):
                    attempt -= 1
        _NAGOLog.session(f"[warn] _ThumbLoader: failed to load thumbnail from {self.url}: {last}")
        self.failed.emit()
