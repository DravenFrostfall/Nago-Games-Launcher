"""SteamGridDB searches and the cover thumbnail cache/loader."""

import hashlib
import os
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, Qt
from PyQt6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath

from .common import _requests, THUMB_CACHE
from .logs import _NAGOLog
from .threads import _NAGOThread


class ArtSiteError(Exception):
    """A site answered, but not with art. The text is shown as it is."""


def site_error(site: str, exc: Exception) -> str:
    """Why a search failed, in plain words. The log gets the real error."""
    if isinstance(exc, ArtSiteError):
        return str(exc)
    if isinstance(exc, _requests().RequestException) and not isinstance(exc, ValueError):
        return f"Couldn't reach {site}. Check your connection."
    return f"{site} isn't working right now. Try again later."


class SGDBWorker(_NAGOThread):
    _log_lifecycle   = False             # one per search and row — too noisy
    results_ready    = pyqtSignal(list)      # list of {id, name}
    covers_ready     = pyqtSignal(list)      # list of {url, thumb, style, width, height}
    error            = pyqtSignal(str)

    _API = "https://www.steamgriddb.com/api/v2/"

    def __init__(self, api_key: str):
        super().__init__()
        self.api_key = api_key
        self._work = None                # what run() does: (signal, function, argument)

    def _get(self, path: str, **params) -> list:
        """One request's results. "Not found" is an empty list, not an error."""
        key = self.api_key.strip().strip('"').strip("'")
        r = _requests().get(self._API + path, params=params, timeout=10,
                            headers={"Authorization": f"Bearer {key}"})
        if r.status_code in (401, 403):
            raise ArtSiteError("Invalid SteamGridDB key. Check Settings.")
        if r.status_code == 404:
            return []
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(f"HTTP {r.status_code}: {data.get('errors')}")
        return data.get("data") or []

    def _games(self, query: str) -> list:
        # The name is part of the address, where a slash would start a new
        # part: "Fate/stay night" never reached the search.
        words = " ".join(query.replace("/", " ").replace("\\", " ").split())
        return self._get("search/autocomplete/" + _requests().utils.quote(words, safe="")) if words else []

    def _art(self, path: str, **params) -> list:
        return [{"url":    it["url"],
                 "thumb":  it.get("thumb") or it["url"],
                 "style":  it.get("style", ""),
                 "width":  it.get("width", 0),
                 "height": it.get("height", 0)}
                for it in self._get(path, limit=50, **params) if it.get("url")]

    def _covers(self, game_id: int) -> list:
        return self._art(f"grids/game/{game_id}", dimensions="600x900,342x482")

    def first_hero(self, name: str, steam_appid: str = "") -> str:
        """The first hero's URL for a game, or "". Steam entries look up by
        app ID, which is exact. The rest take the best match for the name.
        Blocks: call it off the UI thread."""
        heroes = self._art(f"heroes/steam/{steam_appid}") if steam_appid.isdigit() else []
        if not heroes:
            games = self._games(name)
            wanted = name.strip().lower()
            pick = next((g for g in games if (g.get("name") or "").strip().lower() == wanted),
                        games[0] if games else {})
            heroes = self._art(f"heroes/game/{pick['id']}") if pick.get("id") else []
        return heroes[0]["url"] if heroes else ""

    def _begin(self, signal, function, argument):
        self._work = (signal, function, argument)
        self.start()

    def search_game(self, query: str):
        self._begin(self.results_ready, self._games, query)

    def fetch_covers(self, sgdb_game_id: int):
        self._begin(self.covers_ready, self._covers, sgdb_game_id)

    def fetch_heroes(self, sgdb_game_id: int):
        """Wide banner art (SteamGridDB "heroes", 1920x620)."""
        self._begin(self.covers_ready, self._art, f"heroes/game/{sgdb_game_id}")

    def fetch_icons(self, sgdb_game_id: int):
        """Square game icons, for the History list and the tray."""
        self._begin(self.covers_ready, self._art, f"icons/game/{sgdb_game_id}")

    def run(self):
        signal, function, argument = self._work
        try:
            signal.emit(function(argument))
        except Exception as exc:
            _NAGOLog.session(f"[art] SteamGridDB: {type(exc).__name__}: {exc}")
            self.error.emit(site_error("SteamGridDB", exc))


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

    All expensive work — decode, smooth scaling, center-crop,
    top-corner rounding, and the bottom name-scrim gradient — runs here on
    QImage (thread-safe to paint on, unlike QPixmap). The main thread only
    does a cheap QPixmap.fromImage per cover in _on_thumb_loaded.

    Capture the inner cover dimensions and display scale at construction.
    Resample the original just once, directly to the physical target.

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
