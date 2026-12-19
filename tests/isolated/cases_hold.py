"""Hold-to-confirm: only a completed hold acts; letting go early does nothing."""
import time
from unittest.mock import MagicMock

from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QKeyEvent, QMouseEvent

from nago_launcher import removal
from nago_launcher.widgets_base import NAGOHoldButton, NAGOMessageBox
from profile_case import DesktopCase


def _mouse(kind):
    return QMouseEvent(kind, QPointF(5, 5), QPointF(5, 5), Qt.MouseButton.LeftButton,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)


class HoldButton(DesktopCase):
    def wait(self, ms):
        end = time.monotonic() + ms / 1000
        while time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)

    def wait_for(self, done, ms=3000):
        """Until done() or ms pass. A fixed wait failed on a busy CPU, where
        the 120 ms animation ran late."""
        end = time.monotonic() + ms / 1000
        while not done() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)

    def button(self):
        b = NAGOHoldButton("Delete")
        b.HOLD_MS = 120
        hit = MagicMock()
        b.clicked.connect(hit)
        b.resize(120, 34)
        b.show()
        self.addCleanup(b.close)
        return b, hit

    def test_letting_go_early_resets_and_does_nothing(self):
        b, hit = self.button()
        self.assertEqual(b.text(), "Hold to Delete")
        b.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress))
        self.wait(40)
        self.assertGreater(b._progress, 0.0)
        b.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease))
        self.assertEqual(b._progress, 0.0)       # at once, no drain
        self.wait(200)
        hit.assert_not_called()
        self.assertEqual(b._progress, 0.0)

    def test_second_press_after_letting_go_still_needs_a_full_hold(self):
        # A finished animation was left at its end, and the next press
        # jumped to 100% and clicked at once.
        b, hit = self.button()
        for gap in (0, 60):
            b.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress))
            self.wait(60)
            b.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease))
            self.wait(gap)
            b.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress))
            self.assertLess(b._progress, 0.5)
            self.wait(15)
            b.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease))
            self.wait(150)
            hit.assert_not_called()
        b.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress))
        self.wait_for(lambda: hit.called)
        b.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease))
        hit.assert_called_once()

    def test_animation_end_without_a_held_button_never_clicks(self):
        b, hit = self.button()
        b._progress = 1.0
        b._on_finished()
        hit.assert_not_called()

    def test_a_full_hold_clicks_once(self):
        b, hit = self.button()
        b.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress))
        self.wait_for(lambda: hit.called)
        self.wait(50)       # no second click while still held
        b.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease))
        hit.assert_called_once()

    def test_space_holds_and_enter_cannot_skip_it(self):
        b, hit = self.button()
        self.assertFalse(b.autoDefault())
        b.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
        self.wait_for(lambda: hit.called)
        self.wait(50)
        hit.assert_called_once()

    def test_plain_click_when_hold_is_off(self):
        b, hit = self.button()
        b.setHoldRequired(False)
        self.assertEqual(b.text(), "Delete")
        b.click()
        hit.assert_called_once()

    def test_message_box_hold_buttons_keep_their_result_label(self):
        box = NAGOMessageBox("warning", "Delete Prefix", "x", buttons=("Delete", "Cancel"),
                             default_button="Cancel", hold_buttons=("Delete",))
        self.addCleanup(box.close)
        held = [b for b in box.findChildren(NAGOHoldButton)]
        self.assertEqual([b.text() for b in held], ["Hold to Delete"])
        held[0].click()
        self.assertEqual(box.result_label(), "Delete")


class RemoveHold(DesktopCase):
    def test_remove_needs_a_hold_only_for_what_matters(self):
        pfx = self.root / "Demo@1"
        (pfx / "drive_c").mkdir(parents=True)
        (pfx / "system.reg").touch()
        game = dict(id=1, name="Demo", game_type="proton", prefix_owned=1,
                    prefix_path=str(pfx), exe_path="demo.exe")
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(removal, "_db_rows", return_value=[])
        d = removal.RemoveEntryDialog(game, False)
        self.addCleanup(d.close)
        self.assertFalse(d._ok.holdRequired())           # entry only: a click
        d.sw["prefix"].setChecked(True)
        self.assertTrue(d._ok.holdRequired())
        d.sw["prefix"].setChecked(False)
        self.assertFalse(d._ok.holdRequired())
