"""Viewport-driven cover loading shared by the Library and Tools grids."""
from collections import OrderedDict

from PyQt6.QtCore import QTimer

from . import theme
from .art_workers import ThumbnailWorker


class LibraryThumbnails:
    _THUMB_BYTES = 32 * 1024 * 1024

    def _init_thumbnails(self):
        self._tw = None
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.timeout.connect(self._pump_thumbnails)
        self._thumb_gen = 0
        self._thumb_cache = OrderedDict()
        self._thumb_failed = set()
        self._thumb_window = None
        self._thumb_up = False
        self._thumb_wanted = {}
        self._thumb_spec = None

    def _reset_thumbnails(self):
        self._thumb_gen += 1
        self._thumb_timer.stop()
        self._thumb_cache.clear()
        self._thumb_failed.clear()
        self._thumb_window = None
        self._thumb_up = False
        self._thumb_wanted.clear()
        rect = theme.cover_rect(theme.CARD_W, theme.COVER_H)
        self._thumb_spec = (rect.width(), rect.height(), theme.COVER_RADIUS,
                            self.devicePixelRatioF(), not theme._CARD_HOVER_DETAILS)
        if self._tw:
            self._tw.requestInterruption()

    def _refresh_single_cover(self, gid, path):
        card = self._cards.get(gid)
        if card is None:
            return
        # A local replacement may reuse the filename while decoding is in flight.
        if self._tw and any(key == gid for key, _ in self._tw.tasks):
            self._thumb_gen += 1
            self._tw.requestInterruption()
        card.game["cover_path"] = path
        card._set_placeholder()
        card.update()
        self._thumb_cache.pop(gid, None)
        self._thumb_failed.discard(gid)
        self._update_thumbnails(force=True)

    def _update_thumbnails(self, *, force=False):
        if self._thumb_spec is None:
            return
        grid = self.container
        stride = theme.CARD_H + grid._GAP_Y
        top = self.scroll.verticalScrollBar().value() - grid._PAD_Y
        bottom = top + self.scroll.viewport().height() - 1
        cols = grid._cols
        start = max(0, top // stride) * cols
        stop = max(0, bottom // stride + 1) * cols
        window = (start, stop, cols)
        if not force and window == self._thumb_window:
            return
        if self._thumb_window and self._thumb_window[2] == cols:
            old_start, old_stop, _ = self._thumb_window
            if (start, stop) != (old_start, old_stop):
                self._thumb_up = (start, stop) < (old_start, old_stop)
        self._thumb_window = window
        # Visible first. Prefetch the next rows in the scroll direction,
        # nearest first even when moving up. Keep both sides for reversals.
        near = max(0, start - cols)
        above = self._games[near:start] + self._games[max(0, near - cols):near]
        below = self._games[stop:stop + 2 * cols]
        games = self._games[start:stop] + (above + below if self._thumb_up else below + above)
        self._thumb_wanted = {g["id"]: g["cover_path"] for g in games if g.get("cover_path")}
        if (self._tw and self._tw._generation == self._thumb_gen
                and self._outstanding and self._outstanding.isdisjoint(self._thumb_wanted)):
            # Skip the rest of an obsolete batch after a jump. Invalidate
            # skipped results so a quick return never marks them as failed.
            self._thumb_gen += 1
            self._tw.requestInterruption()
        # Retry an unavailable drive when the row returns, never in a tight loop.
        self._thumb_failed.intersection_update(self._thumb_wanted)
        for gid in self._thumb_wanted:
            if gid in self._thumb_cache:
                self._thumb_cache.move_to_end(gid)
                card = self._cards.get(gid)
                if card and not card._has_cover:
                    self._apply_thumbnail(gid)
            elif gid in self._cards:
                self._cards[gid]._cover_pending = gid not in self._thumb_failed
        # Coalesce scrollbar changes and let Qt paint before starting I/O.
        if self._tw is None and any(gid not in self._thumb_cache and gid not in self._thumb_failed
                                    for gid in self._thumb_wanted):
            self._thumb_timer.start(0)

    def thumbnails_busy(self):
        return self._tw is not None or self._thumb_timer.isActive()

    def _pump_thumbnails(self):
        if self._tw is not None:
            return
        tasks = [(gid, path) for gid, path in self._thumb_wanted.items()
                 if gid not in self._thumb_cache and gid not in self._thumb_failed]
        if not tasks:
            return
        width, height, radius, dpr, scrim = self._thumb_spec
        # One small batch bounds both queued Qt images and obsolete work.
        tasks = tasks[:6]
        self._outstanding = {gid for gid, _ in tasks}
        self._tw = ThumbnailWorker(tasks, width, height, radius, dpr,
                                   self._thumb_gen, scrim)
        self._tw.loaded.connect(self._on_thumb_loaded)
        self._tw.finished.connect(self._thumbnails_finished)
        self._tw.finished.connect(self._tw.deleteLater)
        self._tw.start()

    def _thumbnails_finished(self):
        worker, self._tw = self._tw, None
        if worker._generation == self._thumb_gen:
            # Missing or corrupt originals must not cause an endless retry loop.
            for gid in self._outstanding.intersection(self._thumb_wanted):
                self._thumb_failed.add(gid)
                card = self._cards.get(gid)
                if card:
                    card._cover_pending = False
                    card.update()
        self._pump_thumbnails()

    def _on_thumb_loaded(self, gid, image, generation):
        if generation != self._thumb_gen:
            return
        self._outstanding.discard(gid)
        if gid not in self._thumb_wanted:
            return
        self._thumb_cache[gid] = image
        self._apply_thumbnail(gid)
        # All images in a generation have identical physical dimensions.
        limit = max(len(self._thumb_wanted), self._THUMB_BYTES // image.sizeInBytes())
        while len(self._thumb_cache) > limit:
            old, _ = self._thumb_cache.popitem(last=False)
            card = self._cards.get(old)
            if card:
                card._set_placeholder()

    def _apply_thumbnail(self, gid):
        card = self._cards.get(gid)
        if card and card.game["id"] == gid and card.game.get("cover_path") == self._thumb_wanted[gid]:
            card.apply_composed_cover(self._thumb_cache[gid], self._thumb_spec[-1])
