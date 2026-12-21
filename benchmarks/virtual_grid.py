"""Benchmark-only renderer for disposable, pre-cached libraries. No live drag or launches."""

from statistics import median
from time import perf_counter, sleep

from PyQt6.QtCore import QRect
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from benchmarks.audit import ms, rss
from nago_launcher import theme
from nago_launcher.library_page import LibraryPage


class PooledPage(LibraryPage):
    def __init__(self, *args, **kwargs):
        self.spares = []
        self.window = None
        super().__init__(*args, **kwargs)
        self.scroll.verticalScrollBar().valueChanged.connect(self._window_changed)

    def _populate_cards(self):
        for card in self.spares:
            card.deleteLater()
        self.spares.clear()
        self.window = None
        self._reset_thumbnails()

    def _reflow(self):
        grid = self.container
        grid._cols = grid._col_count(self._flow_width())
        grid.setFixedHeight(grid._total_height(len(self._games), grid._cols))
        self.window = None
        self._window_changed()
        self._recenter_empty_labels()

    def _window_changed(self):
        grid = self.container
        if not self._games:
            return
        cols = grid._cols
        stride = theme.CARD_H + grid._GAP_Y
        top = self.scroll.verticalScrollBar().value() - grid._PAD_Y
        bottom = top + self.scroll.viewport().height() - 1
        first = max(0, top // stride - 1) * cols
        stop = min(len(self._games), (bottom // stride + 2) * cols)
        if self.window == (first, stop):
            return
        self.window = first, stop
        games = self._games[first:stop]
        wanted = {g["id"] for g in games}
        for gid in self._cards.keys() - wanted:
            card = self._cards.pop(gid)
            card.hide()
            self.spares.append(card)

        ordered = []
        for i, game in enumerate(games, first):
            gid = game["id"]
            if gid not in self._cards:
                card = self._bind(game)
                self._cards[gid] = card
            card = self._cards[gid]
            card.move(*grid._card_xy(i, grid._cols))
            card.show()
            ordered.append(card)
        grid._first_index = first
        grid._ordered = ordered
        self._update_thumbnails(force=True)
        grid.update()

    def _bind(self, game):
        if self.spares:
            card = self.spares.pop()
            if hasattr(card, "_hover_overlay"):
                card._hover_timer.stop()
                card._hover_overlay.hide()
                card._unhover()
                card._set_hover_rating(False)
                card._name_anim.stop()
                card._name_label.move(4, card._name_rest_y())
            # update_game_data mutates its current dictionary. Swap first.
            card.game = game
            card.update_game_data(game)
            card._set_placeholder()
        else:
            card = self._make_card(game)
        gid = game["id"]
        card.set_running(gid in self.running_ids(), launching=self.lifecycle.preparing(gid))
        return card


def exercise(win, metrics, artwork):
    from pathlib import Path
    from PIL import Image, ImageChops

    page = win.library_page
    grid = page.container
    viewport = page.scroll.viewport()
    bar = page.scroll.verticalScrollBar()
    games = list(page._games)
    max_delta = 0
    metrics["viewport"] = [viewport.width(), viewport.height()]

    def check(label=None):
        nonlocal max_delta
        # Time the input turn and the wait for artwork separately.
        start = perf_counter()
        while page.thumbnails_busy():
            if perf_counter() - start > 10:
                raise RuntimeError("Thumbnail queue did not drain")
            QApplication.processEvents()
        if label:
            metrics[label + "_art_wait_ms"] = ms(start)
        rect = viewport.rect().translated(-grid.pos())
        cards = len(page._cards) + len(getattr(page, "spares", []))
        metrics["max_cards"] = max(metrics.get("max_cards", 0), cards)
        if isinstance(page, PooledPage) and cards > metrics["pool_limit"]:
            raise RuntimeError("Pool grew beyond buffered rows")
        visible = 0
        for i, game in enumerate(page._games):
            x, y = grid._card_xy(i, grid._cols)
            if not rect.intersects(QRect(x, y, theme.CARD_W, theme.CARD_H)):
                continue
            visible += 1
            card = page._cards[game["id"]]
            if (not card.isVisible() or card.game is not game or
                    (card.x(), card.y()) != (x, y) or card._has_cover != artwork or
                    card._name_label.text() != game["name"]):
                raise RuntimeError(f"Incorrect card at {i}")
        if page._games and not visible:
            raise RuntimeError("Blank viewport")
        if label:
            # Repainted placeholder glyphs can differ by a few antialias levels.
            path = Path(f"{label}.png")
            image = viewport.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            pixels = Image.frombytes("RGBA", (image.width(), image.height()),
                                     image.constBits().asstring(image.sizeInBytes()))
            if path.exists():
                with Image.open(path) as other:
                    if other.size != pixels.size:
                        raise RuntimeError("Viewport size changed")
                    delta = max(hi for lo, hi in ImageChops.difference(other, pixels).getextrema())
                    if delta > 3:
                        raise RuntimeError(f"Viewport mismatch at {label}: {delta}")
                    max_delta = max(max_delta, delta)
            else:
                pixels.save(path)

    def timed(action):
        start = perf_counter()
        action()
        QApplication.processEvents()
        QApplication.processEvents()
        return ms(start)

    def limit():
        stride = theme.CARD_H + grid._GAP_Y
        rows = (viewport.height() + stride - 1) // stride
        metrics["pool_limit"] = max(metrics.get("pool_limit", 0), (rows + 3) * grid._cols)

    limit()
    check("initial")
    grid._set_gliding(True)
    # Feed input at roughly 60 Hz without draining the queue between steps.
    # Reverse mid-scroll, then jump twice in consecutive event turns.
    def missing():
        first, stop, _ = page._thumb_window
        return artwork and any(not page._cards[g["id"]]._has_cover
                               for g in page._games[first:stop])

    turns = []
    incomplete = 0
    for i in [*range(1, 41), *range(39, 0, -1)]:
        start = perf_counter()
        turns.append(timed(lambda: bar.setValue(i * 96)))
        incomplete += int(missing())
        while perf_counter() - start < 1 / 60:
            QApplication.processEvents()
            sleep(0.001)
    metrics["burst_p95_ms"] = sorted(turns)[74]
    metrics["incomplete_steps"] = incomplete
    timed(lambda: bar.setValue(bar.maximum() // 2))
    start = perf_counter()
    timed(lambda: bar.setValue(bar.maximum()))
    while missing():
        if perf_counter() - start > 10:
            raise RuntimeError("Missing artwork after rapid jumps")
        QApplication.processEvents()
    metrics["jump_visible_ms"] = ms(start)
    check("burst")
    timed(lambda: bar.setValue(0))
    check()
    steps = []
    for i in range(1, 41):
        steps.append(timed(lambda: bar.setValue(i * 48)))
        check("middle" if i == 17 else None)
    metrics["step_ms"] = median(steps)
    metrics["step_p95_ms"] = sorted(steps)[37]
    metrics["jump_ms"] = timed(lambda: bar.setValue(bar.maximum()))
    check("bottom")
    metrics["back_ms"] = timed(lambda: bar.setValue(0))
    check("return")
    metrics["search_ms"] = timed(lambda: page._apply_filter("Game 000"))
    if len(page._games) != 10:
        raise RuntimeError("Search count")
    check("search")
    timed(lambda: page._apply_filter("no match"))
    check("empty")
    metrics["clear_ms"] = timed(page._apply_filter)
    check("clear")
    width = win.width()
    metrics["resize_ms"] = timed(lambda: win.resize(width + 240, win.height()))
    limit()
    check("wide")
    timed(lambda: win.resize(width, win.height()))

    def restyle():
        theme._apply_stylesheet(QApplication.instance(), dict(page.config, theme="light"))
        for card in page._cards.values():
            card.update_accent(card._accent_color)

    metrics["theme_ms"] = timed(restyle)
    check("light")
    timed(lambda: page._reorder_games(games[0]["id"], -1))
    timed(lambda: bar.setValue(bar.maximum()))
    if page._games != games[1:] + games[:1]:
        raise RuntimeError("Reorder failed")
    check("reordered")
    metrics["end_mib"] = rss()
    # Both processes share the seeded database. Restore order for the next run.
    page._reorder_games(games[0]["id"], games[1]["id"])
    metrics["max_delta"] = max_delta
