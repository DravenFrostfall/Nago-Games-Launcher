"""Covers, banners and icons in Add and Edit. Picks are held until Save."""

from functools import partial
from pathlib import Path

from PyQt6.QtCore import QSize
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QDialog

from .. import art_store
from ..config import clean_sgdb_key, get_setting
from ..widgets_base import NAGOMessageBox
from ..art_workers import SGDBWorker


class GameArtwork:
    _hero_tried: "set" = set()   # game ids already auto-fetched this session

    def _init_art(self):
        self.art = art_store.ArtEdits(self._art_picked, self._art_failed)
        # A hero fetched by itself, or one still downloading from earlier.
        art_store.events.game.connect(self._saved_art_changed)

    def _name_now(self) -> str:
        return self.name_input.toPlainText().strip() or (self.game or {}).get("name") or ""

    def _framing(self) -> tuple:
        return self._banner.zoom(), self._banner.pos(), self._banner.pos_x()

    # ── What the dialog shows ────────────────────────────────────────────────
    def _art_path(self, kind: str) -> str:
        return self.art.path(kind, (self.game or {}).get(f"{kind}_path") or "")

    def _v2_refresh_banner(self):
        if getattr(self, "_banner", None) is None:
            return
        self._v2_refresh_icon_btn()
        self._banner.setImagePath(self._art_path("hero") or self._art_path("cover"))

    def _v2_refresh_icon_btn(self):
        """The button shows the chosen icon, so a pick is visible at once."""
        btn = self._banner.icon_btn
        cur = self._art_path("icon")
        btn.setIcon(QIcon(cur) if cur else QIcon())
        btn.setIconSize(QSize(16, 16))
        btn.setText(" Change icon…" if cur else "Change icon…")

    def _art_picked(self, kind: str):
        if kind == "hero":
            # New art, fresh framing — a zoom chosen for the old image rarely fits.
            self._banner.setFraming(1.0, 50.0, pos_x=50.0)
        self._v2_refresh_banner()

    def _art_failed(self, kind: str, message: str):
        NAGOMessageBox.warning(self, f"{kind.title()} error", message)

    def _saved_art_changed(self, gid: int, _kind: str):
        if gid != (self.game or {}).get("id"):
            return
        row = art_store.db_get_game(gid) or {}
        self.game.update({key: row[key] for key in art_store.ART_COLUMNS if key in row})
        self._v2_refresh_banner()

    # ── Picking ──────────────────────────────────────────────────────────────
    def _v2_auto_hero(self):
        """First Edit of a game with no hero: fetch one quietly, if a
        SteamGridDB key is set. Once per game per session; "-" in hero_path
        means the user removed it on purpose and is never refilled."""
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        gid = self.game.get("id")
        saved = self.game.get("hero_path") or ""
        if (not key or not gid or saved == "-" or (saved and Path(saved).exists())
                or gid in self._hero_tried):
            return
        self._hero_tried.add(gid)
        appid = (self.game.get("exe_path") or "") if self.game.get("game_type") == "steam" else ""
        art_store.fetch_first_hero(gid, saved, partial(
            SGDBWorker(key).first_hero, self.game.get("name") or "", appid))

    def _open_single_picker(self, kind: str):
        from ..art_dialogs import CoverPickerDialog  # late import: art_dialogs imports this module
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        dlg = CoverPickerDialog(key, self._name_now(), self, kind=kind)
        choice = []
        dlg.cover_selected.connect(lambda url: choice.append(("url", url)))
        dlg.cover_local.connect(lambda path: choice.append(("local", path)))
        dlg.cover_cleared.connect(lambda: choice.append(("clear",)))
        if dlg.exec() == QDialog.DialogCode.Accepted and choice:
            self.art.choose(kind, choice[-1])

    def _open_hero_picker(self):
        self._open_single_picker("hero")

    def _open_icon_picker(self):
        self._open_single_picker("icon")

    def _open_art_picker(self):
        """Game art window: cover, hero and icon together. Nothing is written
        until this dialog is saved."""
        from ..art_dialogs import ArtPickerDialog  # late import: art_dialogs imports this module
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        name = self._name_now()
        game = self.game or {}
        # A pick still downloading counts as the current art.
        current = {k: self._art_path(k) or ("loading" if self.art.loading(k) else "")
                   for k in art_store.KINDS}
        removed = [k for k in art_store.KINDS if self.art.removed(k)]
        if game.get("hero_path") == "-" and not self.art.picked("hero"):
            removed.append("hero")
        dlg = ArtPickerDialog(key, name, current, self,
                              current_src={k: self.art.src(k, game.get(f"{k}_src") or "")
                                           for k in art_store.KINDS},
                              icons=self._entity != "tool", removed=removed)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for kind, choice in dlg.choice().items():
            self.art.choose(kind, choice)
        if not self.name_input.toPlainText().strip():
            picked = dlg.search_input.text().strip()
            if picked:
                self.name_input.setPlainText(picked)

    # ── Save and Cancel ──────────────────────────────────────────────────────
    def _commit_art(self):
        art_store.events.game.disconnect(self._saved_art_changed)
        gid = (self.game or {}).get("id")
        if gid:
            self.art.save(gid, self._name_now(), self._framing())
        else:
            # Add: there is no row yet. _add_game saves these to the new one.
            self.result_data.update(art=self.art, art_framing=self._framing())

    def _discard_art(self):
        try:
            art_store.events.game.disconnect(self._saved_art_changed)
        except TypeError:
            pass                    # already closed
        self.art.discard()
