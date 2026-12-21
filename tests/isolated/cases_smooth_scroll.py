"""Wheel input and interruption during a glide, without wall-clock timing."""
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QScrollArea

from nago_launcher.widgets_base import NAGOSmoothScroller
from profile_case import DesktopCase


class SmoothScrollTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.area = QScrollArea()
        self.addCleanup(self.area.deleteLater)
        self.bar = self.area.verticalScrollBar()
        self.bar.setRange(0, 2000)
        self.bar.setSingleStep(20)
        self.bar.setValue(500)
        self.states = []
        self.scroll = NAGOSmoothScroller(self.area, on_glide_changed=self.states.append)
        self.anim = self.scroll._anim
        self.step = self.app.wheelScrollLines() * self.bar.singleStep()

    def wheel(self, dy, pixels=0):
        event = QWheelEvent(QPointF(), QPointF(), QPoint(0, pixels), QPoint(0, dy),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        return self.scroll.eventFilter(self.area.viewport(), event)

    def test_reverse_discards_remaining_travel(self):
        for _ in range(4):
            self.wheel(-120)
        self.anim.setCurrentTime(self.anim.duration() // 6)
        position = self.bar.value()
        self.wheel(120)
        self.anim.setCurrentTime(self.anim.duration())
        self.assertEqual(self.bar.value(), position - self.step)
        self.assertEqual(self.states, [True, False])

    def test_same_direction_preserves_distance(self):
        for _ in range(4):
            self.wheel(-120)
        self.anim.setCurrentTime(self.anim.duration())
        self.assertEqual(self.bar.value(), 500 + 4 * self.step)
        self.assertEqual(self.states, [True, False])

    def test_native_input_takes_over(self):
        self.wheel(-120)
        self.assertFalse(self.wheel(120, pixels=10))
        self.assertEqual(self.states, [True, False])
        self.wheel(-120)
        self.bar.setSliderDown(True)
        self.assertEqual(self.states, [True, False] * 2)
        self.bar.setSliderDown(False)
        self.wheel(-120)
        self.scroll.enabled = False
        self.assertFalse(self.wheel(120))
        self.assertEqual(self.states, [True, False] * 3)

    def test_reverse_at_edge_stops_pending_animation(self):
        self.bar.setValue(0)
        self.wheel(-120)
        self.wheel(120)
        self.assertEqual(self.anim.state(), self.anim.State.Stopped)
        self.assertEqual(self.states, [True, False])
        self.assertEqual(self.bar.value(), 0)

    def test_wheeling_into_limit_does_not_restart_glide(self):
        self.bar.setValue(self.bar.maximum() - self.step)
        self.wheel(-120)
        self.anim.setCurrentTime(20)
        self.wheel(-120)
        self.assertEqual(self.anim.currentTime(), 20)
        self.anim.setCurrentTime(self.anim.duration())
        self.assertEqual(self.bar.value(), self.bar.maximum())

    def test_default_glide_covers_three_quarters_by_half_time(self):
        self.assertEqual(self.anim.duration(), 110)
        self.wheel(-120)
        self.anim.setCurrentTime(55)
        self.assertAlmostEqual(self.bar.value(), 500 + self.step * 0.75, delta=1)
        self.anim.setCurrentTime(110)
        self.assertEqual(self.bar.value(), 500 + self.step)
