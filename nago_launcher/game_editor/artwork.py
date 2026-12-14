"""Staged covers, banners, icons and worker lifetimes."""

from pathlib import Path

from PyQt6.QtCore import QSize
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QDialog

from ..config import clean_sgdb_key, get_setting
from ..common import _pil_image, ART_PATH
from ..logs import _NAGOLog
from .. import editor_data
from ..db import _save_icon_bytes
from ..widgets_base import NAGOMessageBox
from ..prefix import slugify
from ..art_workers import SGDBWorker
from ..install_detect import _DETACHED_COVER_WORKERS


class GameArtwork:
    _hero_tried: "set" = set()   # game ids already auto-fetched this session

    # ── Banner art ───────────────────────────────────────────────────────────
    def _v2_refresh_banner(self):
        b = getattr(self, "_banner", None)
        if b is None:
            return
        self._v2_refresh_icon_btn()
        ph = getattr(self, "_pending_hero_path", "")
        if ph == "__cleared__":
            hero = ""
        else:
            hero = ph or (self.game.get("hero_path") or "")
        if hero and hero != "-" and Path(hero).exists():
            b.setImagePath(hero)
            return
        pc = self._pending_cover_path
        cover = "" if pc == "__cleared__" else (pc or self.game.get("cover_path") or "")
        b.setImagePath(cover)

    def _v2_auto_hero(self):
        """First Edit of a game with no hero: fetch one quietly, if a
        SteamGridDB key is set. Once per game per session; "-" in hero_path
        means the user removed it on purpose and is never refilled."""
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        gid = self.game.get("id")
        hp = self.game.get("hero_path") or ""
        if not key or not gid or hp == "-" or (hp and Path(hp).exists()):
            return
        if gid in self._hero_tried:
            return
        self._hero_tried.add(gid)
        w = SGDBWorker(key)
        self._auto_hw = w
        w.hero_downloaded.connect(self._on_auto_hero)
        w.finished.connect(w.deleteLater)
        w.finished.connect(lambda: setattr(self, "_auto_hw", None))
        _appid = (self.game.get("exe_path") or "") if self.game.get("game_type") == "steam" else ""
        w.auto_hero(gid, self.game.get("name") or "", _appid, stale=hp)

    def _on_auto_hero(self, _gid: int, path: str):
        self.game["hero_path"] = path
        if not getattr(self, "_pending_hero_path", ""):
            self._v2_refresh_banner()

    def _open_hero_picker(self):
        from ..art_dialogs import CoverPickerDialog  # late import: art_dialogs imports this module
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        name = self.name_input.toPlainText().strip() or self.game.get("name", "")
        dlg = CoverPickerDialog(key, name, self, kind="hero")
        _url, _local, _clr = [None], [None], [False]
        dlg.cover_selected.connect(lambda u: _url.__setitem__(0, u))
        dlg.cover_local.connect(lambda p: _local.__setitem__(0, p))
        dlg.cover_cleared.connect(lambda: _clr.__setitem__(0, True))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_hero_choice(("clear",) if _clr[0] else ("local", _local[0]) if _local[0]
                                else ("url", _url[0]) if _url[0] else None, name)

    def _apply_hero_choice(self, sel, name: str):
        """A hero picked in the art window (or the old hero picker): held as
        pending until the dialog is saved."""
        if not sel:
            return
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        _clr = [sel[0] == "clear"]
        _local = [sel[1] if sel[0] == "local" else None]
        _url = [sel[1] if sel[0] == "url" else None]
        if _clr[0]:
            self._set_pending_hero("__cleared__")
        elif _local[0]:
            try:
                ART_PATH.joinpath("heroes").mkdir(parents=True, exist_ok=True)
                dest = ART_PATH / "heroes" / f"{slugify(name or 'game')}_0.jpg"
                _Img = _pil_image()
                img = _Img.open(_local[0]).convert("RGB")
                if img.width > 1600:
                    img = img.resize((1600, max(1, round(img.height * 1600 / img.width))),
                                     getattr(getattr(_Img, "Resampling", _Img), "LANCZOS"))
                img.save(str(dest), "JPEG", quality=88, optimize=True)
                self._set_pending_hero(str(dest))
            except Exception as e:
                NAGOMessageBox.warning(self, "Hero error", str(e))
        elif _url[0]:
            self._v2_park(getattr(self, "_hw", None))
            self._hw = SGDBWorker(key)
            self._hw.hero_downloaded.connect(lambda _g, p: self._set_pending_hero(p))
            self._hw.error.connect(lambda e: NAGOMessageBox.warning(self, "Hero error", e))
            self._hw.finished.connect(self._hw.deleteLater)
            self._hw.download_hero(_url[0], 0, name or "game")

    def _current_icon(self) -> str:
        pi = getattr(self, "_pending_icon_path", "")
        if pi == "__cleared__":
            return ""
        cur = pi or ((self.game or {}).get("icon_path") or "")
        return cur if cur and Path(cur).exists() else ""

    def _v2_refresh_icon_btn(self):
        """The button shows the chosen icon, so a pick is visible at once."""
        b = getattr(self, "_banner", None)
        btn = getattr(b, "icon_btn", None) if b is not None else None
        if btn is None:
            return
        cur = self._current_icon()
        btn.setIcon(QIcon(cur) if cur else QIcon())
        btn.setIconSize(QSize(16, 16))
        btn.setText(" Change icon…" if cur else "Change icon…")

    def _open_icon_picker(self):
        from ..art_dialogs import CoverPickerDialog  # late import: art_dialogs imports this module
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        name = self.name_input.toPlainText().strip() or (self.game or {}).get("name", "")
        dlg = CoverPickerDialog(key, name, self, kind="icon")
        _url, _local, _clr = [None], [None], [False]
        dlg.cover_selected.connect(lambda u: _url.__setitem__(0, u))
        dlg.cover_local.connect(lambda p: _local.__setitem__(0, p))
        dlg.cover_cleared.connect(lambda: _clr.__setitem__(0, True))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_icon_choice(("clear",) if _clr[0] else ("local", _local[0]) if _local[0]
                                else ("url", _url[0]) if _url[0] else None, name)

    def _apply_icon_choice(self, sel, name: str):
        if not sel:
            return
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        _clr = [sel[0] == "clear"]
        _local = [sel[1] if sel[0] == "local" else None]
        _url = [sel[1] if sel[0] == "url" else None]
        if _clr[0]:
            self._set_pending_icon("__cleared__")
        elif _local[0]:
            try:
                self._set_pending_icon(_save_icon_bytes(Path(_local[0]).read_bytes(),
                                                        0, name or "game"))
            except Exception as e:
                NAGOMessageBox.warning(self, "Icon error", str(e))
        elif _url[0]:
            self._v2_park(getattr(self, "_iw", None))
            self._iw = SGDBWorker(key)
            self._iw.icon_downloaded.connect(lambda _g, p: self._set_pending_icon(p))
            self._iw.error.connect(lambda e: NAGOMessageBox.warning(self, "Icon error", e))
            self._iw.finished.connect(self._iw.deleteLater)
            self._iw.download_icon(_url[0], 0, name or "game")

    def _set_pending_icon(self, path: str):
        old = getattr(self, "_pending_icon_path", "")
        if old and old != "__cleared__" and old != path:
            Path(old).unlink(missing_ok=True)
        self._pending_icon_path = path
        self._v2_refresh_icon_btn()

    def _v2_commit_icon(self, gid):
        """Edit Save: pending icon into place as icons/<slug>_<id>.png."""
        pi = getattr(self, "_pending_icon_path", "")
        if not pi:
            return
        old = (self.game or {}).get("icon_path") or ""
        try:
            with editor_data.artwork_change(gid) as change:
                if pi == "__cleared__":
                    if old:
                        _p = Path(old)
                        if _p.exists() and ART_PATH in _p.parents:
                            _p.unlink()
                    change.icon_path = ""
                elif Path(pi).exists():
                    _slug = slugify(self.name_input.toPlainText().strip()
                                    or (self.game or {}).get("name") or "game")
                    final = ART_PATH / "icons" / f"{_slug}_{gid}.png"
                    Path(pi).replace(final)
                    if old and Path(old) != final:
                        _p = Path(old)
                        if _p.exists() and ART_PATH in _p.parents:
                            _p.unlink()
                    change.icon_path = str(final)
        except Exception as e:
            _NAGOLog.session(f"[warn] icon save failed for game {gid}: {e}")
        self._pending_icon_path = ""

    def _set_pending_hero(self, path: str):
        old = getattr(self, "_pending_hero_path", "")
        if old and old != "__cleared__" and old != path:
            Path(old).unlink(missing_ok=True)
        self._pending_hero_path = path
        # New art, fresh framing — a zoom chosen for the old image rarely fits.
        self._banner.setFraming(1.0, 50.0)
        self._v2_refresh_banner()

    @staticmethod
    def _v2_park(w):
        """Detach a hero worker from the dialog; a running one is kept alive
        until it finishes (same keepalive the cover worker uses)."""
        if w is None:
            return
        try:
            running = w.isRunning()
        except RuntimeError:
            return
        for _sig in (w.hero_downloaded, w.icon_downloaded, w.error):
            try:
                _sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        if running:
            _DETACHED_COVER_WORKERS.add(w)
            w.finished.connect(lambda: _DETACHED_COVER_WORKERS.discard(w))

    def _v2_commit_banner(self):
        """Save: hero file into place + framing. Edit only, game id known."""
        from ..art_dialogs import _set_art_src  # late import: art_dialogs imports this module
        gid = self.game.get("id")
        if not gid and getattr(self, "_add_v2", False):
            # Add: no row yet — hand the pending hero and framing to
            # _add_game, which renames it to the new id after the INSERT.
            self._v2_park(getattr(self, "_hw", None))
            self._hw = None
            self.result_data["pending_hero_path"] = getattr(self, "_pending_hero_path", "")
            self._v2_park(getattr(self, "_iw", None))
            self._iw = None
            self.result_data["pending_icon_path"] = getattr(self, "_pending_icon_path", "")
            self._pending_icon_path = ""
            self.result_data["pending_src"] = dict(getattr(self, "_pending_src", None) or {})
            self._pending_src = {}
            self.result_data["banner_zoom"] = self._banner.zoom()
            self.result_data["banner_pos"] = self._banner.pos()
            self.result_data["banner_pos_x"] = self._banner.pos_x()
            self._pending_hero_path = ""
            return
        if not gid:
            return
        self._v2_park(getattr(self, "_iw", None))
        self._iw = None
        self._v2_commit_icon(gid)
        for _k, _v in (getattr(self, "_pending_src", None) or {}).items():
            _set_art_src(gid, _k, _v)
        self._pending_src = {}
        self._v2_park(getattr(self, "_hw", None))
        self._hw = None
        self._v2_park(getattr(self, "_auto_hw", None))
        self._auto_hw = None
        ph = getattr(self, "_pending_hero_path", "")
        old = self.game.get("hero_path") or ""
        try:
            with editor_data.artwork_change(gid) as change:
                if ph == "__cleared__":
                    if old and old != "-":
                        try:
                            _p = Path(old)
                            if _p.exists() and ART_PATH in _p.parents:
                                _p.unlink()
                        except Exception as e:
                            _NAGOLog.session(f"[warn] hero clear: {e}")
                    change.hero_path = "-"
                elif ph and Path(ph).exists():
                    _slug = slugify(self.name_input.toPlainText().strip()
                                    or self.game.get("name") or "game")
                    final = ART_PATH / "heroes" / f"{_slug}_{gid}.jpg"
                    Path(ph).replace(final)
                    if old and old != "-" and Path(old) != final:
                        try:
                            _p = Path(old)
                            if _p.exists() and ART_PATH in _p.parents:
                                _p.unlink()
                        except Exception:
                            pass
                    change.hero_path = str(final)
                change.banner_zoom = self._banner.zoom()
                change.banner_pos = self._banner.pos()
                change.banner_pos_x = self._banner.pos_x()
        except Exception as e:
            _NAGOLog.session(f"[warn] banner save failed for game {gid}: {e}")
        self._pending_hero_path = ""

    def _v2_discard_banner(self):
        self._pending_src = {}
        self._v2_park(getattr(self, "_iw", None))
        self._iw = None
        pi = getattr(self, "_pending_icon_path", "")
        if pi and pi != "__cleared__":
            Path(pi).unlink(missing_ok=True)
        self._pending_icon_path = ""
        self._v2_park(getattr(self, "_hw", None))
        self._hw = None
        self._v2_park(getattr(self, "_auto_hw", None))
        self._auto_hw = None
        ph = getattr(self, "_pending_hero_path", "")
        if ph and ph != "__cleared__":
            Path(ph).unlink(missing_ok=True)
        self._pending_hero_path = ""

    def _open_art_picker(self):
        """Game art window: cover, hero and icon together. Nothing is written
        until this dialog is saved — picks become pending like before."""
        from ..art_dialogs import _art_src_of, ArtPickerDialog  # late import: art_dialogs imports this module
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        name = self.name_input.toPlainText().strip() or (self.game or {}).get("name", "")
        g = self.game or {}
        pc = self._pending_cover_path
        cover = "" if pc == "__cleared__" else (pc or g.get("cover_path") or "")
        ph = getattr(self, "_pending_hero_path", "")
        hero = "" if ph == "__cleared__" else (ph or g.get("hero_path") or "")
        current = {"cover": cover if cover and Path(cover).exists() else "",
                   "hero": hero if hero and hero != "-" and Path(hero).exists() else "",
                   "icon": self._current_icon()}
        psrc = getattr(self, "_pending_src", {})
        srcs = {k: psrc.get(k, g.get(f"{k}_src") or "") for k in ("cover", "hero", "icon")}
        dlg = ArtPickerDialog(key, name, current, self, current_src=srcs,
                              icons=self._entity != "tool")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        ch = dlg.choice()
        if not hasattr(self, "_pending_src"):
            self._pending_src = {}
        for k in ("cover", "hero", "icon"):
            v = _art_src_of(ch.get(k))
            if v is not None:
                self._pending_src[k] = v
        self._apply_cover_choice(ch.get("cover"))
        self._apply_hero_choice(ch.get("hero"), name or "game")
        self._apply_icon_choice(ch.get("icon"), name or "game")
        if not self.name_input.toPlainText().strip():
            picked = dlg.search_input.text().strip()
            if picked:
                self.name_input.setPlainText(picked)

    def _apply_cover_choice(self, sel):
        if not sel:
            return
        if sel[0] == "clear":
            self._on_cover_cleared()
        elif sel[0] == "local":
            self._on_cover_picked_local(sel[1])
        elif sel[0] == "url":
            self._on_cover_picked_url(sel[1])


    def _teardown_cover_worker(self):
        """Detach any in-flight cover-download worker from this dialog.

        Disconnects the dialog's slots so a late-finishing download can't call
        into a dialog that's closing, and — if the worker is still running its
        blocking request — parks it in the module keepalive set so it isn't
        garbage-collected mid-thread (which would crash on SIP cleanup). The
        worker self-evicts and self-deletes when it finishes."""
        dw = self._dw
        self._dw = None
        if dw is None:
            return
        try:
            running = dw.isRunning()
        except RuntimeError:
            return  # underlying C++ object already gone (normal finish path)
        for _sig in (dw.cover_downloaded, dw.error, dw.finished):
            try:
                _sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        if running:
            _DETACHED_COVER_WORKERS.add(dw)
            dw.finished.connect(lambda: _DETACHED_COVER_WORKERS.discard(dw))
            dw.finished.connect(dw.deleteLater)
        else:
            dw.deleteLater()

    def _on_cover_picked_url(self, url: str):
        """Download cover — only called after user clicks Save in picker."""
        name = self.game.get("name") or self.name_input.toPlainText().strip() or "game"
        # Detach any previous worker (parks it if still running) before starting a new one.
        self._teardown_cover_worker()
        self._dw = SGDBWorker(get_setting("sgdb_key", self.config))
        self._dw.cover_downloaded.connect(self._on_cover_downloaded)
        self._dw.error.connect(lambda e: NAGOMessageBox.warning(self, "Cover error", e))
        self._dw.finished.connect(self._dw.deleteLater)
        self._dw.download_cover(url, 0, name)

    def _on_cover_downloaded(self, gid: int, path: str):
        """Cover downloaded — hold as pending, never write to DB yet."""
        if (self._pending_cover_path
                and self._pending_cover_path != "__cleared__"
                and self._pending_cover_path != path):
            if Path(self._pending_cover_path).exists():
                Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = path
        self._refresh_header_cover(path)

    def _on_cover_picked_local(self, path: str):
        """Copy a local image as pending cover, refresh header thumbnail."""
        try:
            ART_PATH.mkdir(parents=True, exist_ok=True)
            name = self.game.get("name") or self.name_input.toPlainText().strip() or "game"
            slug = slugify(name)
            # Use _0 suffix so we never overwrite the existing cover (which uses real id)
            dest = ART_PATH / f"{slug}_0.png"
            # Clean up the previously pending cover FIRST, and never delete the file
            # we're about to write: picking a local cover twice for the same game
            # resolves to the same dest, so unlinking after the save would wipe it.
            _old = self._pending_cover_path
            if _old and _old != "__cleared__" and Path(_old) != dest:
                Path(_old).unlink(missing_ok=True)
            img  = _pil_image().open(path).convert("RGBA")
            img.save(str(dest), "PNG")
            self._pending_cover_path = str(dest)
            self._refresh_header_cover(str(dest))
        except Exception as e:
            NAGOMessageBox.warning(self, "Cover error", str(e))

    def _on_cover_cleared(self):
        """Mark cover as cleared — applied to DB only on Save."""
        if self._pending_cover_path and Path(self._pending_cover_path).exists():
            Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = "__cleared__"
        self._v2_refresh_banner()

    def _refresh_header_cover(self, path: str):
        """Re-render the banner after a cover change."""
        self._v2_refresh_banner()

    def _commit_cover(self):
        # Commit pending cover to DB before accept()
        gid = self.game.get("id")
        if self._pending_cover_path:
            with editor_data.artwork_change(gid) as change:
                if self._pending_cover_path == "__cleared__":
                    if gid:
                        # Delete old cover file from disk before clearing DB
                        old_cover = self.game.get("cover_path", "")
                        if old_cover:
                            try:
                                p = Path(old_cover)
                                if p.exists() and ART_PATH in p.parents:
                                    p.unlink()
                            except Exception as e:
                                _NAGOLog.session(f"[warn] GameDialog._save: failed to delete old cover {old_cover}: {e}")
                        change.cover_path = ""
                else:
                    p = Path(self._pending_cover_path)
                    if p.exists():
                        slug = slugify(self.game.get("name", "game") or
                                       self.name_input.toPlainText().strip() or "game")
                        final_id = gid or 0
                        final = ART_PATH / f"{slug}_{final_id}{p.suffix}"
                        if p != final:
                            p.rename(final)
                        if gid:
                            change.cover_path = str(final)
                        else:
                            # New game — _add_game will handle the DB write after insert
                            self.result_data["pending_cover_path"] = str(final)
            self._pending_cover_path = ""

        # If a cover download is still in flight, don't kill it — detach the
        # dialog's slot and hand the live worker to _add_game via result_data
        # so it can reconnect it once the new game ID is known.
        # If no download is in flight, teardown as normal.
        dw = self._dw
        try:
            still_running = dw is not None and dw.isRunning()
        except RuntimeError:
            # C++ object already deleted (worker finished and deleteLater fired)
            still_running = False
        if still_running:
            try:
                dw.cover_downloaded.disconnect(self._on_cover_downloaded)
            except (TypeError, RuntimeError):
                pass
            self.result_data["cover_worker"] = dw
            self._dw = None
        else:
            self._teardown_cover_worker()
