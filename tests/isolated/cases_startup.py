"""Initial library population and first-use card state."""
from PyQt6.QtGui import QImage

from nago_launcher import config
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


class StartupCardTests(DesktopCase):
    def setUp(self):
        super().setUp()
        con = self.connect()
        con.executemany("INSERT INTO games(name, exe_path) VALUES (?, ?)",
                        [("Alpha", "a"), ("Beta", "b")])
        con.commit()
        self.page = LibraryPage(config.load_config())
        self.page._initial_done = True
        self.addCleanup(self.page.deleteLater)
        self.page.reload("Alpha")
        self.card = self.page._cards[2]

    def test_filtered_card_renders_placeholder_only_when_painted(self):
        card = self.card
        self.assertIs(card.parent(), self.page.container)
        self.assertTrue(card.isHidden())
        self.assertIsNone(card._cover_pixmap)
        self.page._apply_filter()
        self.assertFalse(card.isHidden())
        card.grab()
        first = card._cover_pixmap
        self.assertFalse(first.isNull())
        card.grab()
        self.assertIs(card._cover_pixmap, first)
        card.update_accent("#227755")
        self.assertIsNone(card._cover_pixmap)
        card.grab()
        self.assertIsNot(card._cover_pixmap, first)

    def test_cached_art_skips_placeholder_and_clear_restores_details(self):
        card = self.card
        card.update_card_look(True)
        card.update_playtime(67)
        img = QImage(64, 96, QImage.Format.Format_RGB32)
        img.fill(0x224466)
        card.apply_composed_cover(img)
        render = self.replace(card, "_render_placeholder", wraps=card._render_placeholder)
        card.grab()
        render.assert_not_called()
        self.assertTrue(card._name_label.isHidden())
        self.assertTrue(card._playtime_label.isHidden())
        card._set_placeholder()
        self.assertFalse(card._name_label.isHidden())
        self.assertFalse(card._playtime_label.isHidden())
        card.grab()
        render.assert_called_once()

    def test_badges_created_on_demand_and_reused(self):
        card = self.card
        card.set_running(False)
        card.set_prefix_running(False)
        self.assertIsNone(card._running_dot)
        self.assertIsNone(card._backup_pill)
        self.assertIsNone(card._prefix_pill)
        self.assertIsNone(card._playtime_label)
        card.show_backup_pill("running")
        self.assertFalse(card._backup_pill.isHidden())
        card.set_running(False, launching=True)
        self.assertTrue(card._backup_pill.isHidden())
        dot = card._running_dot
        self.assertIn("Launching", dot.text())
        card.set_running(True)
        self.assertIs(card._running_dot, dot)
        self.assertIn("Running", dot.text())
        card.set_prefix_running(True)
        self.assertFalse(card._prefix_pill._timer.isActive())
        self.page.show()
        self.addCleanup(self.page.hide)
        self.assertFalse(card._prefix_pill._timer.isActive())
        self.page._apply_filter()
        self.assertTrue(card._prefix_pill._timer.isActive())
        self.assertGreater(card._prefix_pill.y(), dot.geometry().bottom())
        card.set_running(False)
        self.assertEqual(card._prefix_pill.y(), 7)
        card.set_prefix_running(False)
        self.assertFalse(card._prefix_pill._timer.isActive())

    def test_first_playtime_and_changes_during_session(self):
        card = self.card
        card.set_running(True)
        card.update_playtime(21)
        self.assertIsNone(card._playtime_label)
        card.set_running(False)
        label = card._playtime_label
        self.assertIn("21m", label.text())
        card.set_running(True)
        self.assertTrue(label.isHidden())
        card.game["playtime_minutes"] = 42
        card.set_running(False)
        self.assertIs(card._playtime_label, label)
        self.assertIn("42m", label.text())
        self.assertFalse(label.isHidden())
        card.update_playtime(0)
        self.assertTrue(label.isHidden())
        card.game["is_tool"] = 1
        card.update_playtime(60)
        self.assertTrue(label.isHidden())
