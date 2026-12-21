"""SteamGridDB art fetching and the cover thumbnail cache/loader."""

import hashlib
import io
import os
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, Qt
from PyQt6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath

from .common import _img_get, _pil_image, _requests, ART_PATH, THUMB_CACHE
from .logs import _NAGOLog
from .db import _save_icon_bytes, db_con
from .prefix import slugify
from .threads import _NAGOThread


class SGDBWorker(_NAGOThread):
    _log_lifecycle   = False             # fires on every search keystroke — too noisy
    results_ready    = pyqtSignal(list)      # list of {id, name, url, thumb}
    covers_ready     = pyqtSignal(list)      # list of {url, thumb, style, mood}
    error            = pyqtSignal(str)
    cover_downloaded = pyqtSignal(int, str)  # game_id, local_path
    hero_downloaded  = pyqtSignal(int, str)  # game_id, local_path (heroes/ JPEG)
    icon_downloaded  = pyqtSignal(int, str)  # game_id, local_path (icons/ PNG)

    def __init__(self, api_key: str):
        super().__init__()
        self._steam_appid   = ""
        self.api_key        = api_key
        self._mode          = None
        self._query         = None
        self._game_id       = None
        self._cover_url     = None
        self._local_game_id = None
        self._game_name     = ""

    def _headers(self):
        key = self.api_key.strip().strip('"').strip("'")
        return {"Authorization": f"Bearer {key}"}

    def _search_url(self, query: str) -> str:
        return f"https://www.steamgriddb.com/api/v2/search/autocomplete/{_requests().utils.quote(query.strip())}"

    @staticmethod
    def _slugify(name: str) -> str:
        """Turn 'Kingdom Come: Deliverance II' into 'Kingdom_Come_Deliverance_II'."""
        return slugify(name, fallback="cover")

    def search_game(self, query: str):
        self._mode  = "search"
        self._query = query
        self.start()

    def fetch_covers(self, sgdb_game_id: int):
        self._mode    = "covers"
        self._game_id = sgdb_game_id
        self.start()

    def fetch_heroes(self, sgdb_game_id: int):
        """Wide banner art (SteamGridDB "heroes", 1920x620) for the Edit
        dialog's header. Emits covers_ready with the same dict shape."""
        self._mode    = "heroes"
        self._game_id = sgdb_game_id
        self.start()

    def fetch_icons(self, sgdb_game_id: int):
        """Square game icons (SteamGridDB "icons"), for the History list.
        Emits covers_ready with the same dict shape."""
        self._mode    = "icons"
        self._game_id = sgdb_game_id
        self.start()

    def download_icon(self, icon_url: str, local_game_id: int, game_name: str = "",
                      out=None):
        self._icon_out      = out           # None: ART_PATH/icons/<slug>_<id>.png
        self._mode          = "download_icon"
        self._cover_url     = icon_url
        self._local_game_id = local_game_id
        self._game_name     = game_name
        self.start()

    def _get_icons(self, path: str) -> list:
        r = _requests().get(f"https://www.steamgriddb.com/api/v2/icons/{path}",
                            params={"limit": 50}, headers=self._headers(), timeout=10)
        if r.status_code == 401:
            raise RuntimeError("Invalid API key — check your SteamGridDB key in Settings.")
        if r.status_code == 404 or not r.text.strip():
            return []
        data = r.json()
        if not data.get("success"):
            return []
        return [{"url":   it.get("url", ""),
                 "thumb": it.get("thumb", it.get("url", "")),
                 "style": it.get("style", ""),
                 "width": it.get("width", 0),
                 "height": it.get("height", 0)} for it in data.get("data", [])]

    def download_hero(self, hero_url: str, local_game_id: int, game_name: str = ""):
        self._mode          = "download_hero"
        self._cover_url     = hero_url
        self._local_game_id = local_game_id
        self._game_name     = game_name
        self.start()

    def auto_hero(self, local_game_id: int, game_name: str, steam_appid: str = "",
                  stale: str = ""):
        """Find and download a hero with no user input, and store it on the
        row itself (from this thread, own connection) so the result survives
        the dialog being closed first. Steam entries look up by appid, which
        is exact; everything else takes the best autocomplete match for the
        name. Silent on every failure — this is a nicety, not a feature the
        user asked for this time."""
        self._mode          = "auto_hero"
        self._local_game_id = local_game_id
        self._game_name     = game_name
        self._steam_appid   = steam_appid or ""
        self._stale_hero    = stale or ""
        self.start()

    def _get_heroes(self, path: str) -> list:
        r = _requests().get(f"https://www.steamgriddb.com/api/v2/heroes/{path}",
                            params={"limit": 50}, headers=self._headers(), timeout=10)
        if r.status_code == 401:
            raise RuntimeError("Invalid API key — check your SteamGridDB key in Settings.")
        if r.status_code == 404 or not r.text.strip():
            return []
        data = r.json()
        if not data.get("success"):
            return []
        return [{"url":   it.get("url", ""),
                 "thumb": it.get("thumb", it.get("url", "")),
                 "style": it.get("style", ""),
                 "mood":  it.get("mood", ""),
                 "width": it.get("width", 0),
                 "height": it.get("height", 0)} for it in data.get("data", [])]

    def _save_hero(self, url: str, local_game_id: int, name: str, tag: str = "") -> str:
        """Download, downscale to the banner's useful width and store as JPEG.
        A 1920 px PNG hero is several MB; the banner is 620 px wide (x DPR),
        so 1600 px covers a 2.5x display with room for the zoom slider."""
        r = _img_get(url, timeout=30)
        r.raise_for_status()
        if not r.content:
            raise RuntimeError("Hero download failed — server returned an empty file.")
        img = _pil_image().open(io.BytesIO(r.content)).convert("RGB")
        if img.width > 1600:
            _h = max(1, round(img.height * 1600 / img.width))
            _Img = _pil_image()
            img = img.resize((1600, _h), getattr(getattr(_Img, "Resampling", _Img), "LANCZOS"))
        out_dir = ART_PATH / "heroes"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{self._slugify(name)}_{local_game_id}{tag}.jpg"
        img.save(str(out_path), "JPEG", quality=88, optimize=True)
        return str(out_path)

    def download_cover(self, cover_url: str, local_game_id: int, game_name: str = ""):
        self._mode          = "download"
        self._cover_url     = cover_url
        self._local_game_id = local_game_id
        self._game_name     = game_name
        self.start()

    def run(self):
        try:
            if self._mode == "search":
                if not self.api_key:
                    self.error.emit("No API key set — add your SteamGridDB key in Settings.")
                    return
                url = self._search_url(self._query)
                r = _requests().get(url, headers=self._headers(), timeout=10)
                if r.status_code == 401:
                    self.error.emit("Invalid API key — check your SteamGridDB key in Settings.")
                    return
                if r.status_code == 403:
                    self.error.emit("API key forbidden — make sure it has read access on SteamGridDB.")
                    return
                if r.status_code == 404:
                    self.error.emit("No games found matching that name.")
                    return
                if not r.text.strip():
                    self.error.emit(f"Empty response from SteamGridDB (HTTP {r.status_code}).")
                    return
                data = r.json()
                if data.get("success"):
                    self.results_ready.emit(data.get("data", []))
                else:
                    self.error.emit((data.get("errors") or ["Unknown error"])[0])

            elif self._mode == "covers":
                r = _requests().get(
                    f"https://www.steamgriddb.com/api/v2/grids/game/{self._game_id}",
                    params={"dimensions": "600x900,342x482", "limit": 50},
                    headers=self._headers(), timeout=10
                )
                if r.status_code == 401:
                    self.error.emit("Invalid API key — check your SteamGridDB key in Settings.")
                    return
                if not r.text.strip():
                    self.error.emit(f"Empty response from SteamGridDB (HTTP {r.status_code}).")
                    return
                data = r.json()
                if data.get("success"):
                    covers = []
                    for item in data.get("data", []):
                        covers.append({
                            "url":   item.get("url", ""),
                            "thumb": item.get("thumb", item.get("url", "")),
                            "style": item.get("style", ""),
                            "mood":  item.get("mood", ""),
                            "width": item.get("width", 0),
                            "height": item.get("height", 0),
                        })
                    self.covers_ready.emit(covers)
                else:
                    self.error.emit("No covers found for this game.")

            elif self._mode == "heroes":
                self.covers_ready.emit(self._get_heroes(f"game/{self._game_id}"))

            elif self._mode == "icons":
                self.covers_ready.emit(self._get_icons(f"game/{self._game_id}"))

            elif self._mode == "download_icon":
                r = _img_get(self._cover_url, timeout=30)
                r.raise_for_status()
                if not r.content:
                    raise RuntimeError("Icon download failed — server returned an empty file.")
                path = _save_icon_bytes(r.content, self._local_game_id, self._game_name,
                                        out=getattr(self, "_icon_out", None))
                self.icon_downloaded.emit(self._local_game_id, path)

            elif self._mode == "download_hero":
                path = self._save_hero(self._cover_url, self._local_game_id,
                                       self._game_name)
                self.hero_downloaded.emit(self._local_game_id, path)

            elif self._mode == "auto_hero":
                if not self.api_key.strip():
                    return
                heroes = []
                if self._steam_appid.isdigit():
                    heroes = self._get_heroes(f"steam/{self._steam_appid}")
                if not heroes and self._game_name.strip():
                    r = _requests().get(self._search_url(self._game_name),
                                        headers=self._headers(), timeout=10)
                    res = (r.json().get("data") or []) if r.status_code == 200 and r.text.strip() else []
                    if res:
                        q = self._game_name.strip().lower()
                        pick = next((g for g in res
                                     if (g.get("name") or "").strip().lower() == q), res[0])
                        if pick.get("id"):
                            heroes = self._get_heroes(f"game/{pick['id']}")
                if not heroes or not heroes[0].get("url"):
                    return
                path = self._save_hero(heroes[0]["url"], self._local_game_id,
                                       self._game_name, tag="_auto")
                _c = db_con()
                _filled = False
                try:
                    # Only fill an empty slot (or one pointing at a file that
                    # no longer exists) — never overwrite a hero the user
                    # picked while this was running.
                    _c.execute("UPDATE games SET hero_path=? WHERE id=? "
                               "AND (COALESCE(hero_path,'')='' OR hero_path=?)",
                               (path, self._local_game_id,
                                getattr(self, "_stale_hero", "") or "\0"))
                    _filled = _c.total_changes > 0
                    _c.commit()
                finally:
                    _c.close()
                if not _filled:
                    Path(path).unlink(missing_ok=True)
                    return
                self.hero_downloaded.emit(self._local_game_id, path)

            elif self._mode == "download":
                r = _img_get(self._cover_url, timeout=30)
                r.raise_for_status()
                if not r.content:
                    self.error.emit("Cover download failed — server returned an empty file.")
                    return
                img = _pil_image().open(io.BytesIO(r.content)).convert("RGBA")
                slug = self._slugify(self._game_name)
                # Suffix with the game id so covers stay unique even if two games share a name
                # PNG is lossless — no compression artifacts softening the cover at display size.
                filename = f"{slug}_{self._local_game_id}.png"
                out_path = ART_PATH / filename
                img.save(str(out_path), "PNG")
                self.cover_downloaded.emit(self._local_game_id, str(out_path))

        except Exception as e:
            self.error.emit(str(e))


# ── Cover thumbnail loader ─────────────────────────────────────────────────────
def _thumb_cache_path(cover: str, cover_w: int, cover_h: int,
                      radius: int, dpr: float, scrim: bool = True) -> "Path | None":
    """THUMB_CACHE file for this cover at this card size. The name hashes
    everything the finished image depends on — the cover file's path, size
    and mtime, the card size, corner radius and display scale — so any change
    simply misses and recomposes; nothing is ever invalidated by hand. None
    when the cover can't be stat'ed."""
    try:
        st = os.stat(cover)
    except OSError:
        return None
    key = (f"v1|{cover}|{st.st_size}|{st.st_mtime_ns}|"
           f"{cover_w}x{cover_h}|{radius}|{round(dpr or 1.0, 3)}"
           + ("" if scrim else "|noscrim"))
    return THUMB_CACHE / (hashlib.sha1(key.encode()).hexdigest() + ".png")


def _prune_thumb_cache(snapshots) -> None:
    """Delete cached covers no longer used (cover replaced, card size or
    display scale changed, game removed). Run off the UI thread, at start."""
    try:
        keep = set()
        for paths, spec in snapshots:
            for path in paths:
                key = _thumb_cache_path(path, *spec)
                if key:
                    keep.add(key.name)
        for f in THUMB_CACHE.glob("*.png"):
            if f.name not in keep:
                try:
                    f.unlink()
                except OSError:
                    pass
    except OSError:
        pass


class ThumbnailWorker(_NAGOThread):
    """Loads AND fully composes card covers off the main thread.

    All expensive work — decode, two-pass smooth downscale, center-crop,
    top-corner rounding, and the bottom name-scrim gradient — runs here on
    QImage (thread-safe to paint on, unlike QPixmap). The main thread only
    does a cheap QPixmap.fromImage per cover in _on_thumb_loaded.

    The scaling math matches the card's own cover path exactly (same DPR
    target, same two-pass SmoothTransformation, same KeepAspectRatioByExpanding
    + center-crop, same corner path) so output is pixel-identical to the old
    main-thread path. Sizes and DPR are captured at construction — a rebuild
    after a card-width change always spawns a fresh worker with fresh values.

    `generation` is echoed back in the loaded signal so LibraryPage can drop
    late emissions from a superseded worker (e.g. card width changed while
    covers were still streaming in) — otherwise stale-size covers could land
    on freshly rebuilt cards.
    """
    _log_lifecycle = False  # spawns frequently during library load — too noisy
    loaded = pyqtSignal(int, QImage, int)   # game_id, composed cover, generation

    def __init__(self, tasks: list, cover_w: int, cover_h: int,
                 radius: int, dpr: float, generation: int,
                 scrim: bool = True):    # tasks: [(game_id, path)]
        super().__init__()
        # scrim=False: no name-fade baked in (Hover details — the card paints
        # it only while hovered).
        self._scrim      = scrim
        self.tasks       = tasks
        self._cover_w    = cover_w
        self._cover_h    = cover_h
        self._radius     = radius
        self._dpr        = dpr or 1.0
        self._generation = generation

    def run(self):
        dpr = self._dpr
        pw  = max(1, round(self._cover_w * dpr))
        ph  = max(1, round(self._cover_h * dpr))
        r   = self._radius * dpr

        for gid, path in self.tasks:
            try:
                if self.isInterruptionRequested():
                    return
                _cp = _thumb_cache_path(path, self._cover_w, self._cover_h,
                                        self._radius, dpr, self._scrim)
                if _cp is None:
                    continue
                if _cp.is_file():
                    cached = QImage(str(_cp))
                    if (cached.width(), cached.height()) == (pw, ph):
                        cached = cached.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
                        cached.setDevicePixelRatio(dpr)
                        self.loaded.emit(gid, cached, self._generation)
                        continue
                src = QImage(path)
                if src.isNull():
                    continue

                # Two-pass downscale to physical target: halve first when source
                # is >2× the target in either dimension, then hit the exact
                # physical size.
                if src.width() > pw * 2 or src.height() > ph * 2:
                    src = src.scaled(max(pw, src.width() // 2),
                                     max(ph, src.height() // 2),
                                     Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                     Qt.TransformationMode.SmoothTransformation)
                result = src.scaled(pw, ph,
                                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                    Qt.TransformationMode.SmoothTransformation)
                # Center-crop any overflow from the expand
                if result.width() > pw or result.height() > ph:
                    x = (result.width()  - pw) // 2
                    y = (result.height() - ph) // 2
                    result = result.copy(x, y, pw, ph)

                # Compose: round top corners + bake the bottom scrim gradient.
                # Painting on QImage is explicitly thread-safe in Qt.
                out = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
                out.fill(Qt.GlobalColor.transparent)
                cp = QPainter(out)
                cp.setRenderHint(QPainter.RenderHint.Antialiasing)
                clip = QPainterPath()
                clip.moveTo(r, 0)
                clip.lineTo(pw - r, 0)
                clip.arcTo(pw - r * 2, 0, r * 2, r * 2, 90, -90)
                clip.lineTo(pw, ph)
                clip.lineTo(0, ph)
                clip.arcTo(0, 0, r * 2, r * 2, 180, -90)
                clip.closeSubpath()
                cp.setClipPath(clip)
                cp.drawImage(0, 0, result)

                # Bottom scrim for name legibility — same stops as the old
                # per-frame paintEvent draw (0 → 170 → 255 alpha, 86px cap),
                # baked once here instead of redrawn on every card repaint.
                # GameCard skips its runtime gradient when _gradient_baked is set.
                if self._scrim:
                    grad_h = min(round(86 * dpr), ph)
                    cg = QLinearGradient(0, ph - grad_h, 0, ph)
                    cg.setColorAt(0.0, QColor(0, 0, 0, 0))
                    cg.setColorAt(0.5, QColor(0, 0, 0, 170))
                    cg.setColorAt(1.0, QColor(0, 0, 0, 255))
                    cp.setPen(Qt.PenStyle.NoPen)
                    cp.setBrush(QBrush(cg))
                    cp.drawRect(0, ph - grad_h, pw, grad_h)
                cp.end()

                # Use the key from before decoding even if the source changed.
                try:
                    _cp.parent.mkdir(parents=True, exist_ok=True)
                    _tmp = _cp.with_suffix(f".{os.getpid()}.{id(self)}.tmp")
                    try:
                        if out.save(str(_tmp), "PNG"):
                            os.replace(_tmp, _cp)
                    finally:
                        _tmp.unlink(missing_ok=True)
                except OSError:
                    pass

                # Tag DPR on the image — QPixmap.fromImage preserves it, so the
                # cover displays at logical cover_w × cover_h on screen.
                out.setDevicePixelRatio(dpr)
                self.loaded.emit(gid, out, self._generation)
            except Exception as e:
                _NAGOLog.session(f"[warn] ThumbnailWorker: failed to load cover for game {gid}: {e}")
