"""Cover loading on real Qt grids with disposable artwork."""
import threading
import time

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
