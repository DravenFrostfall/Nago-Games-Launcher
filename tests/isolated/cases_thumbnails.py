"""Cover loading on real Qt grids with disposable artwork."""
import threading
import time

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QImage
from PyQt6.QtTest import QTest

from nago_launcher import art_workers, config
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


class ThumbnailTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.replace(art_workers, "THUMB_CACHE", self.root / "thumbs")
        self.paths = []
        for i in range(60):
            image = QImage(240, 360, QImage.Format.Format_RGB32)
            image.fill(0x004466 + (i << 16))
            path = str(self.root / f"{i}.png")
            self.assertTrue(image.save(path))
            self.paths.append(path)
        con = self.connect()
        con.executemany("INSERT INTO games(name,exe_path,sort_pos,cover_path) VALUES (?,?,?,?)",
                        [(f"Game {i:02}", str(i), i, path) for i, path in enumerate(self.paths)])
        con.commit()
        self.page = LibraryPage(config.load_config())
        self.page._initial_done = True
        self.page.resize(750, 520)
        self.page.show()
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.drain)

    def drain(self):
        deadline = time.monotonic() + 6
        QTest.qWait(5)
        while self.page.thumbnails_busy() and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertFalse(self.page.thumbnails_busy())

    def test_prefetch_is_bounded_and_follows_jumps_and_search(self):
        page = self.page
        page._THUMB_BYTES = 1  # Retain only the current buffered rows.
        page.reload()
        self.drain()
        self.assertEqual(set(page._thumb_cache), set(page._thumb_wanted))
        self.assertTrue(page._cards[1]._has_cover)
        self.assertFalse(page._cards[60]._has_cover)
        self.assertLess(len(list(art_workers.THUMB_CACHE.glob("*.png"))), 60)
        bar = page.scroll.verticalScrollBar()
        for value in (bar.maximum(), 0, bar.maximum()):
            bar.setValue(value)
        self.drain()
        self.assertTrue(page._cards[60]._has_cover)
        self.assertFalse(page._cards[1]._has_cover)
        self.assertIsNone(page._cards[1]._cover_pixmap)
        page._apply_filter("Game 27")
        self.drain()
        self.assertTrue(page._cards[28]._has_cover)
        self.assertEqual(page._thumb_wanted, {28: self.paths[27]})

    def test_jump_skips_obsolete_batch_and_return_retries(self):
        page = self.page
        entered, resume = threading.Event(), threading.Event()
        original = art_workers._thumb_cache_path
        calls = []

        def block_first(path, *args):
            calls.append(path)
            entered.set()
            resume.wait(3)
            return original(path, *args)

        self.replace(art_workers, "_thumb_cache_path", side_effect=block_first)
        page.reload()
        page._pump_thumbnails()
        bar = page.scroll.verticalScrollBar()
        try:
            self.assertTrue(entered.wait(2))
            bar.setValue(bar.maximum())
            self.assertTrue(page._tw.isInterruptionRequested())
            bar.setValue(0)
        finally:
            resume.set()
        self.drain()
        self.assertEqual(calls[:2], [self.paths[0]] * 2)
        self.assertFalse(page._thumb_failed)
        self.assertTrue(page._cards[1]._has_cover)

    def test_reversal_prefetches_nearest_row_above_first(self):
        page = self.page
        page.reload()
        bar = page.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        bar.setValue(bar.maximum() // 2)
        first, stop, cols = page._thumb_window
        expected = page._games[first:stop] + page._games[first-cols:first]
        self.assertEqual(list(page._thumb_wanted)[:len(expected)], [g["id"] for g in expected])

    def test_first_hover_uses_latest_card_state_and_reuses_controls(self):
        page = self.page
        page.reload()
        card = page._cards[60]
        card.update_accent("#abcdef")
        card.update_game_data({"rating": 3, "playtime_minutes": 120})
        card.update_show_rating(False)
        card.set_running(False, launching=True)
        self.assertFalse(hasattr(card, "_hover_overlay"))
        card._apply_hover()
        overlay = card._hover_overlay
        self.assertTrue(overlay._is_running)
        self.assertEqual(overlay._accent_color, "#abcdef")
        self.assertEqual(overlay.geometry(), card.rect())
        self.assertEqual(card._star_row.value(), 3)
        self.assertFalse(card._name_raised)
        card.set_running(False)
        card.update_show_rating(True)
        card._apply_hover()
        self.assertIs(card._hover_overlay, overlay)
        self.assertFalse(overlay._is_running)
        self.assertTrue(card._name_raised)

    def test_prefix_badge_pauses_while_hidden_and_resumes_only_if_running(self):
        page = self.page
        page.reload()
        card = page._cards[1]
        page.hide()
        card.set_prefix_running(True)
        timer = card._prefix_pill._timer
        self.assertFalse(timer.isActive())
        page.show()
        self.assertTrue(timer.isActive())
        QTest.qWait(30)
        page.showMinimized()
        QTest.qWait(20)
        self.assertFalse(timer.isActive())
        page.showNormal()
        QTest.qWait(20)
        self.assertTrue(timer.isActive())
        card.hide()
        self.assertFalse(timer.isActive())
        self.assertTrue(card.is_prefix_running)
        card.set_prefix_running(False)
        card.show()
        self.assertFalse(timer.isActive())

    def test_hover_follows_the_mouse_after_a_drag(self):
        # Window-level events: Qt's own button and hover tracking is the point.
        page, left = self.page, Qt.MouseButton.LeftButton
        page.reload()
        self.drain()
        grid, window = page.container, page.window().windowHandle()
        launched = []

        def at(card):
            return card.mapTo(page.window(), QPoint(card.width() // 2, card.height() - 40))

        def move(pos):
            QTest.mouseMove(window, pos)
            QTest.qWait(10)

        for target in (0, 1, 2):
            with self.subTest(target=target):
                card, second = grid._ordered[0], at(grid._ordered[1])
                card.launch_requested.connect(launched.append)
                start = at(card)
                end = at(grid._ordered[target]) + QPoint(0 if target else 25, 0)
                move(QPoint(2, 2))
                move(start)
                self.assertTrue(card._hovered)
                QTest.mousePress(window, left, pos=start)
                move((start + end) / 2 + QPoint(0, 12))
                move(end)
                self.assertIs(grid._drag_src_card, card)
                self.assertFalse(card._hovered)
                QTest.mouseRelease(window, left, pos=end)
                self.assertIs(grid._ordered[target], card)
                self.assertTrue(card._hovered)          # dropped under the mouse
                move(QPoint(2, 2))
                self.assertEqual([c for c in grid._ordered if c._hovered], [])
                move(second)
                self.assertEqual([c for c in grid._ordered if c._hovered], [grid._ordered[1]])
        self.assertEqual(launched, [])

    def test_only_a_press_on_the_play_button_launches(self):
        self.page.reload()
        self.drain()
        card = self.page.container._ordered[0]
        card._apply_hover()
        overlay, left, played = card._hover_overlay, Qt.MouseButton.LeftButton, []
        overlay.set_play_visible(True)
        overlay.play_clicked.disconnect()
        overlay.play_clicked.connect(lambda: played.append(1))
        QTest.mouseRelease(overlay, left, pos=overlay._btn_center())
        self.assertEqual(played, [])
        QTest.mouseClick(overlay, left, pos=overlay._btn_center())
        self.assertEqual(played, [1])

    def test_card_hover_drag_and_launch_target_after_scroll(self):
        page = self.page
        page.reload()
        self.drain()
        grid = page.container
        grid._set_gliding(True)
        bar = page.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        bar.setValue(0)
        self.drain()
        a, b = grid._ordered[:2]
        start, end = a.geometry().center(), b.geometry().center()
        QTest.mouseMove(grid, end)
        QTest.mouseMove(grid, start)
        self.assertFalse(a._hovered)
        grid._set_gliding(False)
        QTest.qWait(350)
        self.assertTrue(a._hovered)
        self.assertTrue(a._hover_overlay.isVisible())
        left = Qt.MouseButton.LeftButton
        QTest.mousePress(grid, left, pos=start)
        QTest.mouseMove(grid, end)
        self.assertIs(grid._drag_src_card, a)
        QTest.mouseRelease(grid, left, pos=end)
        self.drain()
        self.assertEqual(grid._ordered[:2], [b, a])
        self.assertIsNone(grid._ghost)
        self.assertIsNone(grid._drag_src_card)
        selected = []
        b.launch_requested.disconnect()
        b.launch_requested.connect(lambda game: selected.append(game["id"]))
        QTest.mouseDClick(b, left)
        QTest.mouseMove(grid, grid.rect().topLeft())
        self.assertEqual(selected, [2])
        self.assertEqual(self.connect().execute(
            "SELECT id FROM games ORDER BY sort_pos LIMIT 2").fetchall()[0][0], 2)

    def test_warm_hits_run_off_ui_thread_and_broken_cache_is_repaired(self):
        page = self.page
        page.reload("Game 00")
        self.drain()
        key, = art_workers.THUMB_CACHE.glob("*.png")
        before = key.stat().st_ino
        threads = []
        original = art_workers._thumb_cache_path

        def record(*args):
            threads.append(threading.current_thread())
            return original(*args)

        self.replace(art_workers, "_thumb_cache_path", side_effect=record)
        page.reload()
        self.drain()
        self.assertTrue(threads)
        self.assertNotIn(threading.current_thread(), threads)
        self.assertEqual(key.stat().st_ino, before)
        self.assertTrue(page._cards[1]._has_cover)
        key.write_bytes(b"broken")
        page.reload()
        self.drain()
        self.assertFalse(QImage(str(key)).isNull())
        self.assertEqual(page._cards[1]._cover_pixmap.devicePixelRatio(), page.devicePixelRatioF())

    def test_rebuild_clear_and_replace_supersede_inflight_cover(self):
        page = self.page
        page.reload("Game 00")
        page._pump_thumbnails()
        self.assertIsNotNone(page._tw)
        page.reload()
        page._refresh_single_cover(1, self.paths[-1])
        self.drain()
        image = page._cards[1]._cover_pixmap.toImage()
        self.assertEqual(image.pixelColor(image.width() // 2, image.height() // 4).red(), 59)
        page._refresh_single_cover(1, self.paths[0])
        page._pump_thumbnails()
        self.assertIsNotNone(page._tw)
        page._refresh_single_cover(1, "")
        self.drain()
        self.assertFalse(page._cards[1]._has_cover)
        self.assertNotIn(1, page._thumb_cache)

    def test_missing_original_falls_back_without_repeated_jobs(self):
        page = self.page
        page.reload("Game 00")
        page._refresh_single_cover(1, str(self.root / "missing.png"))
        self.drain()
        page._reflow()
        self.assertIsNone(page._tw)
        self.assertFalse(page._cards[1]._cover_pending)
        page._cards[1].grab()
        self.assertIsNotNone(page._cards[1]._cover_pixmap)

    def test_pruning_preserves_offscreen_art_and_other_grid(self):
        page = self.page
        page.reload("Game 00")
        self.drain()
        spec = page._thumb_spec
        keys = [art_workers._thumb_cache_path(path, *spec) for path in self.paths[-3:]]
        for key in keys:
            key.touch()
        art_workers._prune_thumb_cache([(self.paths[:-2], spec), ([self.paths[-2]], spec)])
        self.assertEqual([key.exists() for key in keys], [True, True, False])

    def test_native_pixel_detail_survives_first_load_and_disk_cache(self):
        page = self.page
        page.reload("Game 00")
        self.drain()
        card = page._cards[1]
        dpr = page.devicePixelRatioF()
        width = round((card.width() - 2) * dpr)
        height = round((card.height() - 1) * dpr)
        image = QImage(width, height, QImage.Format.Format_RGB32)
        # One-pixel stripes expose even a small extra resize at paint time.
        for x in range(width):
            for y in range(height):
                image.setPixel(x, y, 0xffffff if x % 2 else 0)
        self.assertTrue(image.save(self.paths[0]))
        for source in ("original", "cache"):
            with self.subTest(source=source):
                page.reload()
                self.drain()
                card = page._cards[1]
                self.assertEqual(card._cover_pixmap.size(), image.size())
                rendered = card.grab().toImage()
                values = [rendered.pixelColor(x, height // 3).red()
                          for x in range(width // 4, 3 * width // 4)]
                self.assertTrue(all(abs(a - b) == 255 for a, b in zip(values, values[1:])))
