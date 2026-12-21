"""Measure library interactions and retained dialogs in isolated NAGO profiles."""
import argparse
from collections import Counter
import gc
import json
import os
from pathlib import Path
from time import perf_counter, process_time


def rss():
    pages = int(Path("/proc/self/statm").read_text().split()[1])
    return round(pages * os.sysconf("SC_PAGE_SIZE") / 2**20, 2)


def ms(start):
    return round((perf_counter() - start) * 1000, 3)


class Audit:
    def __init__(self):
        self.metrics = {}

    def instrument(self, page):
        # Wrap only the initial library load, before any interaction. These
        # nested durations are inclusive, so do not sum them with reload.
        self.start = perf_counter()
        self.card_seconds = 0
        make = page._make_card

        def timed_card(game):
            t = perf_counter()
            result = make(game)
            self.card_seconds += perf_counter() - t
            return result

        page._make_card = timed_card
        apply_filter = page._apply_filter

        def timed_filter(*args, **kwargs):
            t = perf_counter()
            apply_filter(*args, **kwargs)
            self.metrics["initial_filter_ms"] = ms(t)
            del page._apply_filter

        page._apply_filter = timed_filter

    def after_reload(self, page, elapsed):
        self.metrics["reload_ms"] = elapsed
        self.metrics["cards_ms"] = round(self.card_seconds * 1000, 3)
        del page._make_card

    def on_turn(self):
        self.metrics["next_turn_ms"] = ms(self.start)

    def exercise(self, win):
        from PyQt6.QtCore import QEvent, QEventLoop, QTimer, Qt
        from PyQt6.QtWidgets import QApplication
        from nago_launcher import db
        from nago_launcher.game_dialog import GameDialog
        from nago_launcher.pages import SettingsDialog

        page = win.library_page
        count = len(page._cards)
        metrics = self.metrics
        metrics["count"] = count

        def wait(milliseconds):
            loop = QEventLoop()
            QTimer.singleShot(milliseconds, Qt.TimerType.PreciseTimer, loop.quit)
            loop.exec()

        def drain():
            for _ in range(2):
                QApplication.processEvents()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            gc.collect()

        def snapshot():
            drain()
            widgets = QApplication.allWidgets()
            return dict(rss_mib=rss(), widgets=len(widgets),
                        game_dialogs=sum(isinstance(w, GameDialog) for w in widgets),
                        settings_dialogs=sum(isinstance(w, SettingsDialog) for w in widgets))

        # Wait beyond the delayed prefix stats scan. Keep the Qt loop running
        # during the sample, without periodic Python polling.
        wait(3200)
        drain()
        metrics["timers"] = dict(Counter(
            f"{type(t.parent()).__name__}/{t.interval()}ms" for t in win.findChildren(QTimer)
            if t.isActive() and not t.isSingleShot()))
        metrics["threads"] = len(list(Path("/proc/self/task").iterdir()))
        begin = perf_counter()
        cpu = process_time()
        wait(5000)
        metrics["idle_cpu_ms"] = round((process_time() - cpu) * 1000, 3)
        metrics["idle_wall_ms"] = ms(begin)
        metrics["idle_rss_mib"] = rss()
        metrics["widget_count"] = len(QApplication.allWidgets())
        metrics["viewport_size"] = [page.scroll.viewport().width(), page.scroll.viewport().height()]
        metrics["timer_count"] = len(page.findChildren(QTimer))
        # Count intersecting cards at the current scroll offset.
        viewport = page.scroll.viewport().rect().translated(-page.container.pos())
        metrics["viewport_cards"] = sum(
            card.geometry().intersects(viewport)
            for card in page._cards.values())

        # Exercise only the visual indicator. No runner or game is started.
        card = next(iter(page._cards.values()))
        card.set_prefix_running(True)
        win.hide()
        drain()
        ticks = []
        card._prefix_pill._timer.timeout.connect(lambda: ticks.append(None))
        cpu = process_time()
        wait(5000)
        metrics["hidden_badge_cpu_ms"] = round((process_time() - cpu) * 1000, 3)
        metrics["hidden_badge_ticks"] = len(ticks)
        win.show()
        drain()
        if not card._prefix_pill._timer.isActive():
            raise RuntimeError("Visible prefix badge did not resume")
        card.set_prefix_running(False)

        category = db.db_add_category("Benchmark")
        con = db.db_con()
        ids = list(page._cards)[::2]
        with con:
            con.executemany("INSERT INTO game_categories(game_id, category_id, sort_pos) VALUES (?,?,?)",
                            [(gid, category, pos) for pos, gid in enumerate(reversed(ids))])
        con.close()

        def timed(name, action):
            start = perf_counter()
            action()
            metrics.setdefault(name, []).append(ms(start))
            QApplication.processEvents()

        bar = page.scroll.verticalScrollBar()
        original_width = win.width()
        for _ in range(5):
            timed("search_ms", lambda: page._apply_filter("Game 000"))
            if len(page._games) != min(10, count):
                raise RuntimeError("Search failed")
            timed("clear_ms", page._apply_filter)
            timed("category_ms", lambda: page._apply_filter(category_id=category))
            if [g["id"] for g in page._games] != ids[::-1]:
                raise RuntimeError("Category order failed")
            page._apply_filter()
            QApplication.processEvents()
            gid = page._games[0]["id"]
            timed("reorder_ms", lambda: page._reorder_games(gid, -1))
            if page._games[-1]["id"] != gid:
                raise RuntimeError("Reorder failed")
            timed("resize_ms", lambda: win.resize(original_width + 240, win.height()))
            if win.width() == original_width:
                raise RuntimeError("Window width did not change")
            win.resize(original_width, win.height())
            QApplication.processEvents()
            if not bar.maximum():
                raise RuntimeError("No scroll range")
            t = perf_counter()
            bar.setValue(bar.maximum())
            QApplication.processEvents()
            metrics.setdefault("scroll_jump_ms", []).append(ms(t))
            bar.setValue(0)
            QApplication.processEvents()

        # Exercise the actual modal slots. Never delete dialogs on behalf of
        # the launcher. Count remaining Qt objects after deferred deletes.
        if count == 50:
            metrics["retained"] = [snapshot()]
            for _ in range(10):
                for name, action, kind in (
                    ("add", win._add_game, GameDialog),
                    ("edit", lambda: page._edit_game(page._games[0]), GameDialog),
                    ("settings", win._show_settings, SettingsDialog),
                ):
                    def dismiss():
                        dialog = QApplication.activeModalWidget()
                        if not isinstance(dialog, kind):
                            raise RuntimeError(f"Expected {name} dialog")
                        dialog.reject()

                    QTimer.singleShot(0, dismiss)
                    action()
                    wait(50)
                metrics["retained"].append(snapshot())
        Path("result.json").write_text(json.dumps(metrics))


if __name__ == "__main__":
    from run import pair
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[50, 250, 500, 1000])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    results = {}
    if min(args.sizes) < 50:
        parser.error("Use a library large enough to scroll (at least 50)")
    for size in args.sizes:
        print(f"Auditing {size} games", flush=True)
        for _, result in pair(size, False, audit=True):
            results[size] = result
    args.output.write_text(json.dumps(results, indent=2) + "\n")
