"""Library card widgets: GameCard, hover overlay, star rating, category buttons."""

import math
import subprocess

from pathlib import Path

from PyQt6.QtCore import (
    pyqtSignal, QEasingCurve, QEvent, QMimeData, QObject, QPoint,
    QPropertyAnimation, QRect, QRectF, Qt, QTimer,
)
from PyQt6.QtGui import (
    QBrush, QColor, QCursor, QDrag, QFont, QFontMetrics, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QFrame, QLabel, QMenu, QPushButton, QScrollArea, QStyle,
    QStyleOptionButton, QWidget,
)

from .config import get_setting
from .common import (
    _human_size, LUDUSAVI_AUTO_BACKUPS, LUDUSAVI_BACKUPS, LUDUSAVI_MANUAL_BACKUPS,
    NAGO_SAVE_BACKUPS, UTIL_NOUN,
)
from .logs import _NAGOLog
from .db import db_con, format_playtime
from .assets import PH
from .theme import _current_theme, _light_tint, _on_accent, _pill_sizes, _t, _tint, DEFAULT_ACCENT
from .icons import _load_phosphor_font, _ph_family, _ph_fill_family
from .menus import _make_menu_row, _make_submenu_row, _menu_stylesheet, _MenuHoverSync
from .prefix import PrefixLookupError, resolve_prefix
from .saves_ui import _db_load_game, ludusavi_folder_name, raw_versions
from .proton import _resolve_game_folder
from .reshade import reshade_game_dir
from .processes import _count_wineprefix_processes
from . import theme  # live settings: read as theme.NAME so changes are seen


# ── Category Drop Container ───────────────────────────────────────────────────
class _CatDropContainer(QWidget):
    """The sidebar VBox that holds all DraggableCategoryButton widgets.
    Owns all drop logic for category reordering — buttons are source-only.
    Draws an insertion-line indicator while a drag is active.

    Auto-scrolls the enclosing QScrollArea when the cursor approaches the
    top/bottom edge during a drag, so dropping into off-screen positions is
    possible without first scrolling manually.
    """

    reorder_requested = pyqtSignal(int, int)  # (src_cat_id, target_cat_id_or_-1)

    MIME = "application/x-nago-category-id"

    # Auto-scroll tuning.  EDGE is how close (in viewport pixels) the cursor
    # must be to the top/bottom edge of the scroll area to trigger scrolling.
    # STEP is the per-tick scroll delta; INTERVAL is the timer period in ms.
    # The values give a smooth ~120px/sec scroll without feeling laggy.
    _AUTOSCROLL_EDGE_PX = 28
    _AUTOSCROLL_STEP_PX = 6
    _AUTOSCROLL_INTERVAL_MS = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._drag_insert_idx: int | None = None
        # The source button's own cat_id while a drag is active, so we can
        # detect "hovering over a self-gap" and dim the indicator instead of
        # showing a misleading drop target.
        self._drag_src_id: int | None = None
        self._accent_color: str = "#6366f1"
        # Auto-scroll state during drag.
        self._autoscroll_timer = QTimer(self)
        self._autoscroll_timer.setInterval(self._AUTOSCROLL_INTERVAL_MS)
        self._autoscroll_timer.timeout.connect(self._on_autoscroll_tick)
        self._autoscroll_dir: int = 0  # -1 = up, 0 = idle, +1 = down

    def set_accent(self, color: str):
        self._accent_color = color

    def _buttons(self) -> list:
        """Return DraggableCategoryButton children in layout order.
        Uses `not isHidden()` rather than `isVisible()` so freshly-added
        buttons that haven't been painted yet still register — `isVisible()`
        returns False until the first paint, which can race with drop events
        during a rebuild."""
        lyt = self.layout()
        if lyt is None:
            return []
        result = []
        for i in range(lyt.count()):
            it = lyt.itemAt(i)
            w = it.widget() if it else None
            if w and isinstance(w, DraggableCategoryButton) and not w.isHidden():
                result.append(w)
        return result

    def _scroll_area(self) -> QScrollArea | None:
        """Walk up the parent chain to find the enclosing QScrollArea (or None
        if this container isn't inside one).  Cached on first call."""
        if hasattr(self, "_cached_scroll_area"):
            return self._cached_scroll_area
        p = self.parentWidget()
        while p is not None:
            if isinstance(p, QScrollArea):
                self._cached_scroll_area = p
                return p
            p = p.parentWidget()
        self._cached_scroll_area = None
        return None

    def _is_self_gap(self, insert_idx: int) -> bool:
        """True if dropping at insert_idx would be a no-op because the gap is
        immediately above or immediately below the source button itself."""
        if self._drag_src_id is None:
            return False
        btns = self._buttons()
        n = len(btns)
        if n == 0:
            return False
        # Find the source's current position.
        src_pos = next((i for i, b in enumerate(btns) if b.cat_id == self._drag_src_id), -1)
        if src_pos < 0:
            return False
        # The gap *above* src (insert_idx == src_pos) and the gap *below* src
        # (insert_idx == src_pos + 1) both resolve to the same position.
        return insert_idx == src_pos or insert_idx == src_pos + 1

    def _insert_idx_for_pos(self, pos) -> int:
        """Return insertion index based on Y position among buttons."""
        btns = self._buttons()
        n = len(btns)
        if n == 0:
            return 0
        py = pos.y()
        for i, btn in enumerate(btns):
            mid = btn.geometry().center().y()
            if py < mid:
                return i
        return n

    def _indicator_y(self, insert_idx: int) -> int:
        """Y coordinate (top of gap) for the insertion indicator."""
        btns = self._buttons()
        n = len(btns)
        if n == 0:
            return self.layout().contentsMargins().top() if self.layout() else 0
        if insert_idx >= n:
            return btns[-1].geometry().bottom() + 2
        geo = btns[insert_idx].geometry()
        if insert_idx == 0:
            return geo.top() - 2
        prev_geo = btns[insert_idx - 1].geometry()
        return (prev_geo.bottom() + geo.top()) // 2

    # ── Auto-scroll during drag ───────────────────────────────────────────────

    def _update_autoscroll(self, event_pos):
        """Decide whether to be scrolling up/down based on the cursor's
        proximity to the viewport edges.  Called from dragMoveEvent."""
        sa = self._scroll_area()
        if sa is None:
            self._stop_autoscroll()
            return
        vp = sa.viewport()
        # Translate the event position (in container coords) to viewport coords.
        global_pt = self.mapToGlobal(event_pos.toPoint() if hasattr(event_pos, "toPoint") else event_pos)
        local_in_vp = vp.mapFromGlobal(global_pt)
        y = local_in_vp.y()
        h = vp.height()
        edge = self._AUTOSCROLL_EDGE_PX
        if y < edge and y >= 0:
            self._start_autoscroll(-1)
        elif y > h - edge and y <= h:
            self._start_autoscroll(+1)
        else:
            self._stop_autoscroll()

    def _start_autoscroll(self, direction: int):
        if self._autoscroll_dir == direction:
            return
        self._autoscroll_dir = direction
        if not self._autoscroll_timer.isActive():
            self._autoscroll_timer.start()

    def _stop_autoscroll(self):
        if self._autoscroll_dir != 0:
            self._autoscroll_dir = 0
        if self._autoscroll_timer.isActive():
            self._autoscroll_timer.stop()

    def _on_autoscroll_tick(self):
        sa = self._scroll_area()
        if sa is None or self._autoscroll_dir == 0:
            self._stop_autoscroll()
            return
        bar = sa.verticalScrollBar()
        bar.setValue(bar.value() + self._autoscroll_dir * self._AUTOSCROLL_STEP_PX)
        # Re-evaluate the insertion index — the buttons under the cursor have
        # moved, so the gap our indicator points at must move with them.
        self.update()

    # ── Drag events ───────────────────────────────────────────────────────────

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(self.MIME):
            event.acceptProposedAction()
            # Cache the source id so _is_self_gap can dim the indicator while
            # hovering over no-op positions.
            try:
                self._drag_src_id = int(bytes(event.mimeData().data(self.MIME)).decode())
            except Exception:
                self._drag_src_id = None
            self._drag_insert_idx = self._insert_idx_for_pos(event.position())
            self.update()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(self.MIME):
            event.acceptProposedAction()
            new_idx = self._insert_idx_for_pos(event.position())
            if new_idx != self._drag_insert_idx:
                self._drag_insert_idx = new_idx
                self.update()
            self._update_autoscroll(event.position())
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._drag_insert_idx = None
        self._drag_src_id = None
        self._stop_autoscroll()
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._drag_insert_idx = None
        self._stop_autoscroll()
        self.update()
        if not event.mimeData().hasFormat(self.MIME):
            self._drag_src_id = None
            return event.ignore()
        try:
            src_id = int(bytes(event.mimeData().data(self.MIME)).decode())
        except Exception:
            self._drag_src_id = None
            return event.ignore()
        insert_idx = self._insert_idx_for_pos(event.position())
        btns = self._buttons()
        n = len(btns)
        # Resolve insert_idx (a *gap* index, 0..n) to a target_id (the button
        # that the source should land just before).  target_id == -1 means
        # "append at end".
        #
        # The elif fallback handles the "dropped onto own gap" case: if the
        # candidate at insert_idx IS the source itself, we point at the next
        # button instead.  _reorder_categories then computes a no-op move,
        # which is the correct behavior — the user dropped where the source
        # already was.
        target_id = -1
        if insert_idx < n:
            candidate = btns[insert_idx]
            if candidate.cat_id != src_id:
                target_id = candidate.cat_id
            elif insert_idx + 1 < n:
                target_id = btns[insert_idx + 1].cat_id
        event.acceptProposedAction()
        self._drag_src_id = None
        self.reorder_requested.emit(src_id, target_id)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._drag_insert_idx is None:
            return
        y = self._indicator_y(self._drag_insert_idx)
        lm = self.layout().contentsMargins().left() if self.layout() else 4
        rm = self.layout().contentsMargins().right() if self.layout() else 4
        # Inset the pill from the column walls so it reads as a floating
        # indicator rather than something glued to the edges.
        side_inset = 8
        x1 = lm + side_inset
        x2 = self.width() - rm - side_inset
        if x2 <= x1:
            return
        # Pill geometry: thin, centered on y.  Halo is a softer, larger pill
        # behind it for a subtle glow without the harsh line cap of QPen.
        pill_h = 2
        halo_h = 6
        pill_rect = QRectF(x1, y - pill_h / 2, x2 - x1, pill_h)
        halo_rect = QRectF(x1 - 4, y - halo_h / 2, (x2 - x1) + 8, halo_h)

        # Dim the indicator when hovering over a self-gap (drop = no-op) so the
        # user gets feedback that they're at the source's current position.
        dim = self._is_self_gap(self._drag_insert_idx)
        accent = QColor(self._accent_color)
        halo = QColor(self._accent_color)
        if dim:
            accent.setAlpha(90)
            halo.setAlpha(18)
        else:
            accent.setAlpha(255)
            halo.setAlpha(55)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        # Halo first, then pill on top.
        p.setBrush(QBrush(halo))
        p.drawRoundedRect(halo_rect, halo_h / 2, halo_h / 2)
        p.setBrush(QBrush(accent))
        p.drawRoundedRect(pill_rect, pill_h / 2, pill_h / 2)
        p.end()


class _RunDot(QWidget):
    """Small accent dot inside a sidebar button: something from that page or
    category is running. Steady, no animation. Placed by
    MainWindow._place_run_dots so every dot sits on one column."""
    SIZE = 8

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def paintEvent(self, _e):
        app = QApplication.instance()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor((app.property("nagoAccent") if app else None) or DEFAULT_ACCENT))
        p.drawEllipse(QRectF(0.5, 0.5, self.SIZE - 1, self.SIZE - 1))
        p.end()


class _PrefixRunPill(QWidget):
    """Card badge while Run File in Prefix is going: a round dark chip with a
    Windows 11-style ring (an arc that spins while it stretches and shrinks).
    No text, so it fits every card size next to the playtime badge. One
    timer per badge, running only while it's shown."""
    SIZE = 28      # chip diameter
    RING = 16      # ring diameter

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.SIZE, self.SIZE)
        self._t = 0
        self._timer = QTimer(self)
        self._timer.setInterval(16)          # ~60 fps, two arcs — cheap
        self._timer.timeout.connect(self._tick)
        self.hide()

    def start(self):
        self._t = 0
        self.show()
        self.raise_()

    def stop(self):
        self.hide()

    def showEvent(self, event):
        super().showEvent(event)
        # A run can start while its page or the entire launcher is hidden.
        if not self.window().isMinimized():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self):
        self._t += 16
        self.update()

    def paintEvent(self, _e):
        app = QApplication.instance()
        accent = QColor((app.property("nagoAccent") if app else None) or DEFAULT_ACCENT)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = QColor(accent)
        border.setAlpha(115)
        p.setPen(QPen(border, 1))
        p.setBrush(QColor(12, 12, 18, 235))
        p.drawEllipse(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))
        # Head spins at a steady speed; the tail lags and catches up, so the
        # arc grows to ~260° and shrinks back to ~20° every 1.3 s.
        phase = (self._t % 1300) / 1300.0
        sweep = 20 + 240 * (0.5 - 0.5 * math.cos(phase * 2 * math.pi))
        head = (self._t * 0.36) % 360            # one turn per second
        o = (self.SIZE - self.RING) / 2
        ring = QRectF(o, o, self.RING, self.RING)
        track = QColor(accent)
        track.setAlpha(45)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(track, 2.6))
        p.drawEllipse(ring)
        pen = QPen(accent.lighter(115), 2.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(ring, int(-head * 16), int(sweep * 16))
        p.end()


class _RunDotPlacer(QObject):
    """Re-places the running dots when a row they sit in changes size."""
    def __init__(self, place, parent=None):
        super().__init__(parent)
        self._place = place

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Resize:
            self._place()
        return False


class DraggableCategoryButton(QPushButton):
    """A category sidebar button that initiates a drag to reorder.
    Drop logic lives entirely in _CatDropContainer — this widget is drag-source only.

    Keyboard: emits delete_requested / rename_requested when the button has
    keyboard focus and Delete or F2 is pressed.  Scoping to focused-button-only
    (rather than to the active category) means the user must have explicitly
    interacted with the button — protecting against accidental destructive
    actions while the user is elsewhere in the UI.
    """

    MIME = "application/x-nago-category-id"

    delete_requested = pyqtSignal(int)  # cat_id
    rename_requested = pyqtSignal(int)  # cat_id

    def __init__(self, text: str, cat_id: int, parent=None):
        super().__init__(text, parent)
        self.cat_id = cat_id
        self.full_name = text
        self._drag_start_pos: QPoint | None = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            self._elide()

    def _elide(self):
        """A name too long for the row ends in "…" (full name in the tooltip)
        instead of being cut mid-letter. Measured in the bold weight the row
        takes when selected, so selecting it never pushes the text further."""
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = self.full_name
        room = self.style().subElementRect(
            QStyle.SubElement.SE_PushButtonContents, opt, self).width()
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold)
        shown = QFontMetrics(f).elidedText(self.full_name, Qt.TextElideMode.ElideRight, max(0, room))
        if shown != self.text():
            self.setText(shown)
        self.setToolTip(self.full_name if shown != self.full_name else "")

    def keyPressEvent(self, event):
        # Only fire when focus is on this button; QShortcut would be global,
        # which is not what we want for a destructive action.
        k = event.key()
        if k == Qt.Key.Key_Delete:
            self.delete_requested.emit(self.cat_id)
            event.accept()
            return
        if k == Qt.Key.Key_F2:
            self.rename_requested.emit(self.cat_id)
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return super().mouseMoveEvent(event)
        if self._drag_start_pos is None:
            return super().mouseMoveEvent(event)
        if (event.pos() - self._drag_start_pos).manhattanLength() < QApplication.startDragDistance():
            return super().mouseMoveEvent(event)
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(self.MIME, str(self.cat_id).encode("utf-8"))
        drag.setMimeData(mime)
        snap = self.grab()
        # Match canvas DPR to snap so HiDPI screens get a crisp preview.
        preview = QPixmap(snap.size())
        preview.setDevicePixelRatio(snap.devicePixelRatioF())
        preview.fill(Qt.GlobalColor.transparent)
        p = QPainter(preview)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setOpacity(0.88)
        p.drawPixmap(0, 0, snap)
        p.end()
        drag.setPixmap(preview)
        drag.setHotSpot(self._drag_start_pos)
        drag.exec(Qt.DropAction.MoveAction)
        self._drag_start_pos = None


# ── Game Card Widget ───────────────────────────────────────────────────────────
class _CardHoverOverlay(QWidget):
    """Transparent overlay widget that draws the accent hover outline and a
    centered play button over the cover area.  Clicking the play button (or
    anywhere inside the play circle) immediately emits play_clicked so the
    game launches without waiting for Qt's double-click timer."""

    play_clicked = pyqtSignal()

    # Radius of the play-button circle as a fraction of cover width.
    _BTN_RATIO = 0.15

    def __init__(self, accent_color: str, parent=None):
        super().__init__(parent)
        self._accent_color = accent_color
        # Do NOT set WA_TransparentForMouseEvents — we need clicks on the
        # play button.  The cover area below the meta strip is where the
        # button lives; clicks outside that circle fall through via ignore().
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._is_running = False
        self._play_visible = True
        self._btn_hovered = False  # True when cursor is inside the play circle
        self._btn_pressed = False  # a press began inside the play circle
        self.setMouseTracking(True)

    def set_accent(self, color: str):
        self._accent_color = color
        self.update()

    def set_play_visible(self, visible: bool):
        """Show or hide the play button (controlled by Settings)."""
        self._play_visible = visible
        self.update()

    def set_running(self, running: bool):
        """When the game is running, suppress the play button."""
        self._is_running = running
        self._btn_hovered = False
        self.update()

    def hideEvent(self, event):
        """Reset hover state when the overlay is hidden (mouse left the card)."""
        self._btn_hovered = False
        super().hideEvent(event)

    def fade_in(self):
        """Show overlay."""
        self.show()

    def fade_out(self):
        """Hide overlay."""
        self.hide()

    def _cover_h(self) -> int:
        """Height of the cover — full card height, no strip."""
        return self.height()

    def _btn_center(self) -> QPoint:
        return QPoint(self.width() // 2, self._cover_h() // 2)

    def _btn_radius(self) -> int:
        return max(18, int(self.width() * self._BTN_RATIO))

    def mouseMoveEvent(self, event):
        r = self._btn_radius()
        delta = event.pos() - self._btn_center()
        inside = (delta.x() ** 2 + delta.y() ** 2) <= r ** 2
        if inside != self._btn_hovered:
            self._btn_hovered = inside
            self.update()
        event.ignore()

    def mousePressEvent(self, event):
        # Right-click: set the context-menu-open flag on the parent card so
        # paintEvent draws the tint immediately, then ignore so the event
        # propagates to GameCard.contextMenuEvent.
        if event.button() == Qt.MouseButton.RightButton:
            card = self.parent()
            if card is not None:
                card._context_menu_open = True
                self.show()
                self.setWindowOpacity(1.0)
                self.repaint()   # synchronous — must flush before exec() blocks
            event.ignore()
            return
        # Accept press inside the circle to prevent it falling through to drag,
        # but don't launch yet — wait for release.
        if event.button() == Qt.MouseButton.LeftButton:
            self._btn_pressed = False
        if event.button() == Qt.MouseButton.LeftButton and not self._is_running and self._play_visible:
            r = self._btn_radius()
            delta = event.pos() - self._btn_center()
            if delta.x() ** 2 + delta.y() ** 2 <= r ** 2:
                self._btn_pressed = True
                event.accept()
                return
        event.ignore()

    def mouseReleaseEvent(self, event):
        # Only launch if the button was pressed and released inside the circle:
        # dragging away cancels, and dropping a dragged card there isn't a click.
        pressed = self._btn_pressed
        if event.button() == Qt.MouseButton.LeftButton:
            self._btn_pressed = False
        if (event.button() == Qt.MouseButton.LeftButton and pressed
                and not self._is_running and self._play_visible):
            r = self._btn_radius()
            delta = event.pos() - self._btn_center()
            if delta.x() ** 2 + delta.y() ** 2 <= r ** 2:
                self.play_clicked.emit()
                event.accept()
                return
        event.ignore()

    def paintEvent(self, event):
        if self.width() <= 0 or self.height() <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setClipRect(self.rect())

        # ── Context-menu tint + boosted outline ─────────────────────────────
        card = self.parent()
        ctx_open = getattr(card, "_context_menu_open", False)
        if ctx_open:
            accent_tint = QColor(self._accent_color)
            accent_tint.setAlpha(50)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(accent_tint))
            p.drawRoundedRect(self.rect(), theme.CARD_RADIUS, theme.CARD_RADIUS)

        # ── Accent outline ────────────────────────────────────────────────
        # Pen is 3px normally; boosted to 5px while context menu is open.
        # Drawn centered on the rect edge — inset by 1px so stroke sits just
        # inside the card border. Radius reduced by 1 to match the visual corner.
        outline_w = 5 if ctx_open else 3
        pen = QPen(QColor(self._accent_color), outline_w)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), theme.CARD_RADIUS - 1, theme.CARD_RADIUS - 1)

        # ── Play button (suppressed while game is running or hidden by settings) ──
        if self._is_running or not self._play_visible:
            p.end()
            return
        cx = self.width() // 2
        cy = (self._cover_h() - 70) // 2 + 30
        r  = self._btn_radius()

        hovered = self._btn_hovered
        accent  = QColor(self._accent_color)

        # Circle background — solid accent fill on hover, dark otherwise
        p.setPen(Qt.PenStyle.NoPen)
        if hovered:
            bg = QColor(accent)
            bg.setAlpha(220)
        else:
            bg = QColor(0, 0, 0, 200)
        p.setBrush(QBrush(bg))
        p.drawEllipse(QPoint(cx, cy), r, r)

        # Ring — white on hover (contrasts against accent fill), accent otherwise
        if hovered:
            ring_color = QColor(255, 255, 255, 160)
        else:
            ring_color = QColor(accent)
            ring_color.setAlpha(200)
        ring_pen = QPen(ring_color, 1.5)
        p.setPen(ring_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPoint(cx, cy), r, r)

        # Play triangle — white, but dark on yellow and sky accents. Larger on hover.
        tri_size = max(6, int(r * 0.42 * (1.15 if hovered else 1.0)))
        tx = cx - tri_size // 2
        ty = cy
        triangle = QPainterPath()
        triangle.moveTo(tx,                   ty - tri_size)
        triangle.lineTo(tx + tri_size * 1.55, ty)
        triangle.lineTo(tx,                   ty + tri_size)
        triangle.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(_on_accent(accent.name()) if hovered else "#ffffff"))
        p.drawPath(triangle)

        p.end()


def _star_fill_color() -> str:
    """Filled-star yellow. Deeper gold on light theme so it reads on a white
    dialog surface; warm gold on dark. Themed via _t(), never a bare literal."""
    return _t("#FFC93C", "#E0A800")


def _star_empty_color() -> str:
    """Empty-star outline grey, theme-aware."""
    return _t("#4a4a54", "#c8c8cc")


class StarRating(QWidget):
    """Interactive 5-star, half-step rating widget.

    - Click a star to set; click the current value again to clear to 0.
    - Hovering previews the value under the cursor (left half = x.5, right = x.0).
    - The empty outline is painted from the Phosphor Regular family; the filled
      portion from the Fill family, clipped to a fraction of the cell width so
      any half-step renders as a true partial fill (no dedicated half glyph
      needed, and not limited to halves if that ever changes).
    - "Armed" gates interaction without hiding the widget — used by GameCard's
      hover row to show the current rating immediately but require a short
      hover dwell before clicks are accepted, so passing the mouse over a card
      never accidentally edits a rating. Defaults to True (dialog usage has no
      such cooldown).
    """
    rating_changed = pyqtSignal(float)

    def __init__(self, value: float = 0.0, star_px: int = 26, parent=None):
        super().__init__(parent)
        self._star_px = star_px
        self._gap = max(4, star_px // 6)
        self._value = self._snap(value)
        self._hover = None
        self._armed = True
        self.setMouseTracking(True)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setFixedSize(self._star_px * 5 + self._gap * 4, self._star_px + 4)

    def setArmed(self, armed: bool):
        """Enable/disable click and hover-preview interaction without hiding
        the widget. Disarming also clears any live hover preview."""
        self._armed = armed
        if not armed and self._hover is not None:
            self._hover = None
            self.update()

    @staticmethod
    def _snap(v) -> float:
        v = max(0.0, min(5.0, float(v or 0)))
        return round(v * 2) / 2.0

    def value(self) -> float:
        return self._value

    def setValue(self, v):
        self._value = self._snap(v)
        self.update()
        self.rating_changed.emit(self._value)

    def _value_at(self, x: int) -> float:
        cell = self._star_px + self._gap
        idx = max(0, min(4, int(x // cell)))
        within = x - idx * cell
        half = 0.5 if within < self._star_px / 2 else 1.0
        return idx + half

    def mouseMoveEvent(self, e):
        if not self._armed:
            return
        self._hover = self._snap(self._value_at(int(e.position().x())))
        self.update()

    def leaveEvent(self, e):
        self._hover = None
        self.update()

    def mousePressEvent(self, e):
        if not self._armed:
            return
        if e.button() == Qt.MouseButton.RightButton:
            # Right-click anywhere on the stars clears to unrated.
            self._value = 0.0
            self._hover = None
            self.update()
            self.rating_changed.emit(self._value)
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        v = self._snap(self._value_at(int(e.position().x())))
        # Click the value that's already set → clear to unrated.
        self._value = 0.0 if v == self._value else v
        self._hover = self._value if self._value else None
        self.update()
        self.rating_changed.emit(self._value)

    def contextMenuEvent(self, e):
        # Right-click is "clear rating" (handled in mousePressEvent). Accept the
        # context-menu event so it never propagates to a parent — on a GameCard
        # that would otherwise open the card's context menu on top of the clear.
        e.accept()

    def paintEvent(self, e):
        _load_phosphor_font()
        eff = self._hover if self._hover is not None else self._value
        empty_fam = _ph_family()
        fill_fam = _ph_fill_family() or empty_fam
        if not empty_fam:
            return
        glyph = chr(PH.get("star", 0x0020))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        ef = QColor(getattr(self, "empty_color", None) or _star_empty_color())
        ff = QColor(_star_fill_color())
        f_empty = QFont(empty_fam); f_empty.setPixelSize(self._star_px)
        f_fill = QFont(fill_fam);  f_fill.setPixelSize(self._star_px)
        cell = self._star_px + self._gap
        for i in range(5):
            x = i * cell
            r = QRectF(x, 2, self._star_px, self._star_px)
            p.setFont(f_empty); p.setPen(ef)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, glyph)
            frac = max(0.0, min(1.0, eff - i))
            if frac > 0:
                p.save()
                p.setClipRect(QRectF(x, 2, self._star_px * frac, self._star_px))
                p.setFont(f_fill); p.setPen(ff)
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, glyph)
                p.restore()
        p.end()


class GameCard(QFrame):
    launch_requested       = pyqtSignal(dict)
    edit_requested         = pyqtSignal(dict)
    delete_requested       = pyqtSignal(int)
    history_requested      = pyqtSignal(int)   # Move to History (games only)
    delete_prefix_requested= pyqtSignal(dict)
    cover_requested        = pyqtSignal(dict)
    categories_requested   = pyqtSignal(dict)
    show_log_requested     = pyqtSignal(dict)
    hide_requested         = pyqtSignal(dict)   # (game dict) — toggle hidden state
    force_terminate_requested = pyqtSignal(dict)
    run_in_prefix_requested   = pyqtSignal(dict)   # (game dict) — right-click "Run File in Prefix"
    stop_prefix_run_requested = pyqtSignal(dict)   # (game dict) — right-click "Stop Run in Prefix"
    kill_prefix_procs_requested = pyqtSignal(dict) # (game dict) — right-click "Kill Prefix Processes"

    _STAR_ARM_DELAY = 600   # ms hover dwell before the rating stars accept clicks

    def __init__(self, game: dict, accent_color: str = DEFAULT_ACCENT, parent=None):
        super().__init__(parent)
        self.game = game
        self._accent_color = accent_color
        self.setObjectName("gameCard")
        self.setFixedSize(theme.CARD_W, theme.CARD_H)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        # Clip all child widget painting to the card's rounded outline.
        # QSS border-radius only affects the frame's own background paint —
        # it doesn't clip children. setMask() creates a real pixel-level clip
        # that applies to everything rendered inside the widget.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self._build()
        # Shadow is painted by _LibraryGrid.paintEvent using a cached
        # Pillow-generated Gaussian pixmap — no per-card graphics effect.

        self._name_raised = False   # target state: True = raised (hovering)

        # Respect the "show play button" setting — read from config at card creation.
        # Updated live via update_play_button() when settings change.
        self._play_button_enabled = bool(get_setting("show_play_button"))
        # Respect the "show rating" setting — hover star row + name slide.
        # Updated live via update_show_rating() when settings change.
        self._show_rating = bool(get_setting("show_rating"))
        # True while the right-click context menu is open — used by the hover
        # overlay to hold the accent outline + tint even though leaveEvent fires
        # when the menu takes focus.
        self._context_menu_open = False

        # Settings › Library › Card details (module flag, set from the config
        # by LibraryPage; updated live via update_card_look).
        self._details_hover = theme._CARD_HOVER_DETAILS
        self._hovered = False
        self._details_ready = True
        self._sync_details()

    def _ensure_hover_controls(self):
        # Most cards never receive pointer input. Create their two widgets,
        # animation and dwell timers together on first hover or context menu.
        if hasattr(self, "_hover_overlay"):
            return
        # Transparent overlay raised above all children — draws the hover outline
        # and play button on top of the cover image without affecting layout.
        self._hover_overlay = _CardHoverOverlay(self._accent_color, self)
        self._hover_overlay.setGeometry(self.rect())
        self._hover_overlay.set_running(self.is_running or self.is_launching)
        self._hover_overlay.hide()
        self._hover_overlay.raise_()
        # Hover delay timer — shows play button after 300ms
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(
            lambda: self._hover_overlay.set_play_visible(self._play_button_enabled)
        )
        self._hover_overlay.play_clicked.connect(
            lambda: self.launch_requested.emit(self.game)
        )
        _sr_px = max(16, round(theme.CARD_W * 22 / 185))   # scales with card size
        self._star_row = StarRating(self.game.get("rating") or 0, star_px=_sr_px, parent=self)
        self._star_row.hide()
        self._star_row.rating_changed.connect(self._on_rating_edited)
        self._star_lift = self._star_row.height() + 2
        # Name slide animation — retargeted from the current pos on rapid
        # enter/leave so fast sweeps across the grid never queue or snap.
        self._name_anim = QPropertyAnimation(self._name_label, b"pos", self)
        self._name_anim.setDuration(150)
        self._name_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._name_anim.finished.connect(self._on_name_anim_done)
        # Star row must sit ABOVE the hover overlay so it receives mouse events
        # (the overlay covers the whole card and would swallow clicks otherwise).
        self._star_row.raise_()
        self._star_row.setArmed(False)   # locked until _STAR_ARM_DELAY of hover dwell
        self._star_arm_timer = QTimer(self)
        self._star_arm_timer.setSingleShot(True)
        self._star_arm_timer.setInterval(self._STAR_ARM_DELAY)
        self._star_arm_timer.timeout.connect(lambda: self._star_row.setArmed(True))

    def _sync_details(self):
        """Name and playtime: always shown, or (Hover details) only on the
        hovered card. A card without cover art always shows its name — the
        placeholder has nothing else to tell games apart."""
        show = (not self._details_hover) or self._hovered or not self._has_cover
        self._name_label.setVisible(show)
        self._refresh_playtime_badge(show)
        self.update()

    def _refresh_playtime_badge(self, show: bool = True):
        """The one place the playtime badge's text, size and visibility are
        decided — all from self.game. They used to be set at different
        places: the text only by update_playtime, visibility from the dict.
        The dict can change without update_playtime (the context menu
        re-reads the row from the DB, which mid-session checkpoints have
        already bumped), so a first session ending with nothing left to
        credit — a force-terminate right after a checkpoint — showed the
        badge with the text it had at 0 minutes: an empty dark box.
        Hidden while running (the Running dot owns the card then), on tools,
        at zero, and when Card details hides the details."""
        pt = format_playtime(self.game.get("playtime_minutes") or 0)
        if not (show and pt) or self.game.get("is_tool") or self.is_running or self.is_launching:
            if self._playtime_label is not None:
                self._playtime_label.hide()
            return
        if self._playtime_label is None:
            self._create_playtime_label()
        lbl = self._playtime_label
        if getattr(self, "_pt_shown_text", None) != pt:
            self._pt_shown_text = pt
            self._set_playtime_text(pt)
            lbl.adjustSize()
            w = self.width() if self.width() > 0 else getattr(self, "_cover_w", theme.CARD_W)
            lbl.move(w - lbl.width() - 7, 7)
        lbl.setVisible(not self._pt_crowded())

    def _pt_crowded(self) -> bool:
        """Small card + long playtime: no room beside the Run in Prefix ring,
        so the playtime steps aside until the run ends."""
        pill = getattr(self, "_prefix_pill", None)
        if pill is None or not getattr(self, "is_prefix_running", False) or pill.y() > 7:
            return False
        return self._playtime_label.x() < pill.x() + pill.width() + 4

    def update_card_look(self, details_hover: bool):
        """Live-apply Settings › Library › Card details."""
        self._details_hover = bool(details_hover)
        self._sync_details()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w = self.width()
        h = self.height()
        LABEL_H = 64
        LABEL_BOTTOM_OFFSET = 8
        if hasattr(self, '_name_label'):
            _y = h - LABEL_H - LABEL_BOTTOM_OFFSET
            if getattr(self, "_name_raised", False):
                _y -= self._star_lift
            self._name_label.setGeometry(4, _y, w - 8, LABEL_H)
        if hasattr(self, '_star_row'):
            self._position_rating_row()
        if getattr(self, '_playtime_label', None) is not None:
            self._playtime_label.move(w - self._playtime_label.width() - 7, 7)
        if hasattr(self, '_hover_overlay') and self._hover_overlay.width() > 0:
            self._hover_overlay.setGeometry(0, 0, w, h)

    def update_accent(self, accent_color: str):
        self._accent_color = accent_color
        if hasattr(self, "_hover_overlay"):
            self._hover_overlay.set_accent(accent_color)
        if not self._has_cover:
            self._set_placeholder()

    def update_play_button(self, visible: bool):
        """Enable or disable the play button on this card."""
        self._play_button_enabled = visible

    def enterEvent(self, event):
        # During a smooth-wheel glide the grid suppresses hover: cards
        # sweeping under a stationary cursor would ripple half-raised
        # names otherwise. The grid re-applies hover on glide end via
        # _apply_hover(). Standalone cards (Edit dialog preview) have no
        # _gliding parent attribute → always False.
        if not getattr(self.parentWidget(), "_gliding", False):
            self._apply_hover()
        super().enterEvent(event)

    def _apply_hover(self):
        """Full hover-enter reaction. Called from enterEvent and from the
        grid's glide-end resync."""
        self._ensure_hover_controls()
        self._hover_overlay.set_play_visible(False)
        self._hover_overlay.fade_in()
        self._hover_timer.start(300)
        self._hovered = True
        self._sync_details()
        # Slide the name up and reveal the editable star row beneath it.
        self._set_hover_rating(True)

    def leaveEvent(self, event):
        if not hasattr(self, "_hover_overlay"):
            return super().leaveEvent(event)
        self._hover_timer.stop()
        self._hover_overlay.set_play_visible(False)
        # Do not hide the overlay while the context menu is open — the menu
        # opening causes Qt to send leaveEvent which would kill the tint.
        # Same guard for the star row / raised name.
        if not self._context_menu_open:
            self._hover_overlay.fade_out()
            self._set_hover_rating(False)
            self._unhover()
        super().leaveEvent(event)

    def _unhover(self):
        self._hovered = False
        self._sync_details()

    def _build(self):
        # ── No QLayout — the card is a fixed canvas ───────────────────────
        # Cover pixmap is stored and drawn in paintEvent directly.
        # All child widgets are positioned absolutely with move()/setGeometry().
        # Nothing participates in a layout so card size never shifts.

        self._cover_pixmap: QPixmap | None = None
        self._cover_pending = False
        self._has_cover = False
        # True when the cover pixmap already contains the bottom scrim gradient
        # (covers composed off-thread by ThumbnailWorker). paintEvent skips its
        # runtime gradient draw for these. _set_placeholder() output
        # has no baked scrim, so it resets this to False.
        self._gradient_baked = False
        self._cover_w = theme.CARD_W
        self._cover_h = theme.COVER_H

        # ── Title label — inside cover, bottom-aligned over gradient ────────
        LABEL_H = 64
        LABEL_BOTTOM_OFFSET = 8
        self._name_label = QLabel(self.game["name"], self)
        self._name_label.setWordWrap(True)
        self._name_label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self._name_label.setObjectName("cardNameLabel")
        # Geometry deferred to resizeEvent — card may be resized after _build (dialog cover)
        self._name_label.setGeometry(4, theme.COVER_H - LABEL_H - LABEL_BOTTOM_OFFSET, theme.CARD_W - 8, LABEL_H)

        # Most cards never show these badges. Allocate them on first use.
        self.is_running = False
        self.is_launching = False
        self.is_prefix_running = False
        self._running_dot = None
        self._prefix_pill = None
        self._backup_pill = None
        self._playtime_label = None

    def _create_playtime_label(self):
        self._playtime_label = QLabel(self)
        self._playtime_label.setTextFormat(Qt.TextFormat.RichText)
        self._playtime_label.setObjectName("playtimeBadge")
        _pip, _ptp, _ppv, _pph, _pr = _pill_sizes()
        self._playtime_label.setStyleSheet(
            f"background: rgba(10,10,14,0.70); color: #e4e4e7;"
            f" font-size: {_ptp}px; font-weight: 600;"
            f" padding: {_ppv}px {_pph}px; border-radius: {_pr}px;"
        )
        if hasattr(self, "_hover_overlay"):
            self._playtime_label.stackUnder(self._hover_overlay)

    def _set_playtime_text(self, text: str):
        """Set playtime label with a small clock icon prefix using Phosphor font."""
        ph_fam = _ph_family()
        clock_char = chr(PH["clock"])
        _icon_px, _text_px, *_ = _pill_sizes()
        if ph_fam and text:
            self._playtime_label.setText(
                f"<span style='font-family:{ph_fam}; font-size:{_icon_px}px;'>{clock_char}</span>"
                f"<span style='font-size:{_text_px}px;'> {text}</span>"
            )
        else:
            self._playtime_label.setText(text)

    def update_playtime(self, minutes: int):
        """Refresh the playtime badge on the cover without a full reload."""
        self.game["playtime_minutes"] = minutes
        self._sync_details()   # text, size, visibility (_refresh_playtime_badge)

    def update_game_data(self, d: dict):
        """Update card metadata in-place after an edit — no rebuild, no flash."""
        self.game.update(d)
        self._name_label.setText(d.get("name", self.game.get("name", "")))
        # Sync the hover star row with a rating edited via the Edit dialog.
        # blockSignals — setValue emits rating_changed, which would loop back
        # into a redundant DB write.
        if hasattr(self, "_star_row"):
            self._star_row.blockSignals(True)
            self._star_row.setValue(self.game.get("rating") or 0)
            self._star_row.blockSignals(False)
            self._position_rating_row()

    def _set_placeholder(self):
        self._cover_pixmap = None
        self._cover_pending = False
        self._has_cover = False
        self._gradient_baked = False
        self._sync_details()

    def _render_placeholder(self) -> QPixmap:
        # Only paint initials for cards that reach the viewport before their
        # artwork. A cache hit can skip this allocation entirely.
        dpr = self.devicePixelRatioF()
        rect = theme.cover_rect(self._cover_w, self._cover_h)
        pw = max(1, round(rect.width() * dpr))
        ph = max(1, round(rect.height() * dpr))

        base = QPixmap(pw, ph)
        base.fill(Qt.GlobalColor.transparent)
        p = QPainter(base)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        # Background gradient — adapts to current theme
        _is_light = _current_theme() == "light"
        grad = QLinearGradient(0, 0, 0, ph)
        if _is_light:
            grad.setColorAt(0.0, QColor(_light_tint("#e8e8ec")))
            grad.setColorAt(1.0, QColor(_light_tint("#dcdce0")))
        else:
            grad.setColorAt(0.0, QColor(_tint("#2a2a30")))
            grad.setColorAt(1.0, QColor(_tint(theme.DARK_CARD_BG)))
        p.setBrush(QBrush(grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(0, 0, pw, ph)

        # Centre mark — tools get a Phosphor wrench glyph (matches the sidebar
        # Tools icon); games keep their up-to-2-char initials. Same muted colour
        # and centring for both so the placeholder family reads consistently.
        # Gated on is_tool so game cards render byte-identical to before.
        p.setPen(QColor(_light_tint("#c4c4cf")) if _is_light else QColor(_tint("#3a3a42")))
        _drew_glyph = False
        if self.game.get("is_tool"):
            fam = _ph_family()
            if fam:
                gfont = QFont(fam)
                gfont.setPixelSize(max(12, int(pw * 0.34)))
                p.setFont(gfont)
                p.drawText(QRect(0, 0, pw, ph),
                           Qt.AlignmentFlag.AlignCenter,
                           chr(PH.get("wrench", 0x0020)))
                _drew_glyph = True
        if not _drew_glyph:
            # Game initials — up to 2 chars, centered (also the fallback if the
            # Phosphor font failed to load for a tool).
            name = self.game.get("name", "")
            words = name.split()
            if len(words) >= 2:
                initials = (words[0][0] + words[1][0]).upper()
            elif words:
                initials = words[0][:2].upper()
            else:
                initials = "?"

            font_size = max(12, int(pw * 0.28))
            font = QFont("Inter", font_size)
            font.setWeight(QFont.Weight.Bold)
            p.setFont(font)
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(initials)
            th = fm.height()
            p.drawText((pw - tw) // 2, (ph - th) // 2 + fm.ascent(), initials)

        # Subtle accent line at bottom
        accent = self._accent_color
        line_h = max(2, int(ph * 0.018))
        grad2 = QLinearGradient(0, 0, pw, 0)
        grad2.setColorAt(0.0, Qt.GlobalColor.transparent)
        grad2.setColorAt(0.4, QColor(accent))
        grad2.setColorAt(0.6, QColor(accent))
        grad2.setColorAt(1.0, Qt.GlobalColor.transparent)
        p.setBrush(QBrush(grad2))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(0, ph - line_h, pw, line_h)

        p.end()

        # Round the top corners
        r = theme.COVER_RADIUS * dpr
        rounded = QPixmap(pw, ph)
        rounded.fill(Qt.GlobalColor.transparent)
        rp = QPainter(rounded)
        rp.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.moveTo(r, 0)
        clip.lineTo(pw - r, 0)
        clip.arcTo(pw - r * 2, 0, r * 2, r * 2, 90, -90)
        clip.lineTo(pw, ph)
        clip.lineTo(0, ph)
        clip.arcTo(0, 0, r * 2, r * 2, 180, -90)
        clip.closeSubpath()
        rp.setClipPath(clip)
        rp.drawPixmap(0, 0, base)
        rp.end()
        rounded.setDevicePixelRatio(dpr)
        return rounded

    def apply_composed_cover(self, img: QImage, baked: bool = True):
        """Apply a fully composed cover from ThumbnailWorker — already scaled,
        corner-rounded, and (baked=True) scrim-baked off-thread. Main-thread
        cost is one QPixmap.fromImage (DPR tag is preserved by fromImage).
        baked=False: composed without the name-fade (Hover details) — the
        card paints it itself, only while hovered."""
        self._cover_pixmap   = QPixmap.fromImage(img)
        self._cover_pending = False
        self._has_cover      = True
        self._gradient_baked = bool(baked)
        if self._details_hover and hasattr(self, "_details_ready"):
            self._sync_details()
        else:
            self.update()


    def paintEvent(self, event):
        """Draw the card background and cover image directly — no QLabel involved."""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()
        r = theme.CARD_RADIUS

        # ── Clip everything to the rounded card shape ─────────────────────
        clip = QPainterPath()
        clip.addRoundedRect(0, 0, w, h, r, r)
        p.setClipPath(clip)

        # ── Card background ───────────────────────────────────────────────
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(_t(theme.DARK_CARD_BG, "#ececf1"))))
        p.drawRoundedRect(QRectF(0, 0, w, h), r, r)

        # ── Cover image ───────────────────────────────────────────────────
        # Keep the name visible while loading. Rendering a throwaway initials
        # pixmap for every card on a scrollbar jump stalls the input turn.
        if self._cover_pixmap is None and not self._cover_pending:
            self._cover_pixmap = self._render_placeholder()
        if self._cover_pixmap:
            # Draw at native pixel size. Fractional scaling can put the inset
            # between physical pixels, where bilinear filtering softens text.
            rect = theme.cover_rect(self._cover_w, self._cover_h)
            p.drawPixmap(rect.topLeft(), self._cover_pixmap)

        # ── Cover gradient — dark scrim over bottom of cover for name legibility ──
        # Skipped when the scrim is already baked into the cover pixmap
        # (ThumbnailWorker path) — drawing it again would double-darken.
        # Hover details: the fade exists for the name, so it shows only when
        # the name does (hovered card, or a card with no cover art).
        _fade_shown = (not getattr(self, "_details_hover", False)
                       or getattr(self, "_hovered", False) or not self._has_cover)
        if not getattr(self, '_no_gradient', False) and not self._gradient_baked and _fade_shown:
            _grad_h = min(86, self._cover_h)
            _grad_y = self._cover_h - _grad_h
            _cg = QLinearGradient(0, _grad_y, 0, self._cover_h)
            _cg.setColorAt(0.0, QColor(0, 0, 0, 0))
            _cg.setColorAt(0.5, QColor(0, 0, 0, 170))
            _cg.setColorAt(1.0, QColor(0, 0, 0, 255))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(_cg))
            p.drawRect(QRect(1, _grad_y, self._cover_w - 2, _grad_h))

        # ── Bottom strip (only when card is taller than cover area) ───────
        strip_h = h - self._cover_h
        if strip_h > 0:
            p.setBrush(QBrush(QColor(_t(theme.DARK_CARD_BG, "#ececf1"))))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRect(QRect(0, self._cover_h, w, strip_h))

        # ── Border ────────────────────────────────────────────────────────
        # Card details on hover: a quieter outline too — with the labels gone,
        # a bright frame on every card was the next loudest thing on screen.
        _quiet = getattr(self, "_details_hover", False)
        pen = QPen(QColor(_t("#2c2c32", "#d6d6dd") if _quiet else _t("#3d3d44", "#c8c8d0")), 1.5)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), r, r)

        p.end()

    def show_backup_pill(self, state: str) -> None:
        """
        Show the auto-backup result pill on the card.
        state: 'running' | 'success' | 'partial' | 'failed' | 'nosaves' | 'unconfirmed'
        Auto-dismisses after 2s (success) or 3s (failed).
        """
        _STYLES = {
            "running": ("Backing up…",   "rgba(10,25,45,0.92)",  "rgba(59,130,246,0.45)",  "#93c5fd"),
            "success": ("Saved ✓",       "rgba(15,35,20,0.92)",  "rgba(34,197,94,0.45)",   "#4ade80"),
            "failed":  ("Backup failed", "rgba(45,10,10,0.92)",  "rgba(239,68,68,0.45)",   "#f87171"),
            # Custom paths: one of them had no files.
            "partial": ("Saved, some skipped", "rgba(45,32,8,0.92)", "rgba(245,158,11,0.45)", "#fbbf24"),
            # Nothing to back up is not a failure (new game, no save yet).
            "nosaves": ("Backup found nothing", "rgba(28,30,36,0.92)", "rgba(148,163,184,0.45)", "#cbd5e1"),
            # Ludusavi mode with a match nobody confirmed: skipped, not failed.
            "unconfirmed": ("Match not confirmed", "rgba(45,32,8,0.92)", "rgba(245,158,11,0.45)", "#fbbf24"),
        }
        text, bg, border, color = _STYLES.get(state, _STYLES["running"])
        if self._backup_pill is None:
            self._backup_pill = QLabel(self)
        self._backup_pill.setText(text)
        self._backup_pill.setStyleSheet(
            f"font-size:13px; font-weight:700; padding:4px 9px; border-radius:6px;"
            f"background:{bg}; border:1px solid {border}; color:{color};"
        )
        self._backup_pill.adjustSize()
        self._backup_pill.move(7, 7)
        self._backup_pill.show()
        self._backup_pill.raise_()
        delay = {"success": 3000, "partial": 5000, "failed": 5000, "nosaves": 3000, "unconfirmed": 5000}.get(state, 0)
        if delay:
            QTimer.singleShot(delay, self._dismiss_backup_pill)

    def _dismiss_backup_pill(self):
        """Hide the backup pill."""
        if self._backup_pill is not None:
            self._backup_pill.hide()

    # ── Hover rating helpers ───────────────────────────────────────────────

    def _name_rest_y(self) -> int:
        """Resting y of the name label (today's bottom-anchored position)."""
        return self.height() - 64 - 8   # LABEL_H, LABEL_BOTTOM_OFFSET

    def _position_rating_row(self):
        """Center the star row at the bottom of the cover. Called on resize."""
        w = self.width()
        LABEL_BOTTOM_OFFSET = 8
        y = self.height() - self._star_row.height() - LABEL_BOTTOM_OFFSET
        self._star_row.move((w - self._star_row.width()) // 2, y)

    def _set_hover_rating(self, up: bool):
        """Slide the name label up/down and show/hide the star row.
        Stars appear only after the upward slide finishes; they hide
        immediately on the way down so the title never crosses them.
        Interaction stays locked (StarRating.setArmed(False)) until
        _STAR_ARM_DELAY of hover dwell, so a passing hover never edits."""
        if not hasattr(self, "_star_row"):
            return
        enabled = self._show_rating and not getattr(self, "_chip_disabled", False)
        if up and not enabled:
            return
        self._name_raised = up and enabled
        if not self._name_raised:
            self._star_row.hide()
            self._star_row.setArmed(False)
            self._star_arm_timer.stop()
        target_y = self._name_rest_y() - (self._star_lift if self._name_raised else 0)
        cur = self._name_label.pos()
        if cur.y() == target_y:
            self._on_name_anim_done()
            return
        self._name_anim.stop()
        self._name_anim.setStartValue(cur)
        self._name_anim.setEndValue(QPoint(4, target_y))
        self._name_anim.start()

    def _on_name_anim_done(self):
        """Reveal the star row once the name finishes sliding up, and start
        the arm-delay countdown before clicks are accepted."""
        if self._name_raised and self._star_row is not None:
            self._position_rating_row()
            self._star_row.show()
            self._star_row.raise_()
            self._star_arm_timer.start()

    def _on_rating_edited(self, value: float):
        """Persist a rating set/cleared directly on the card's star row."""
        self.game["rating"] = value
        gid = self.game.get("id")
        if gid is None:
            return
        try:
            con = db_con()
            con.execute("UPDATE games SET rating=? WHERE id=?", (value, gid))
            con.commit()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[warn] card rating write failed for id={gid}: {e}")

    def update_show_rating(self, visible: bool):
        """Live-apply the Settings 'Show rating' checkbox to this card."""
        self._show_rating = bool(visible)
        if not hasattr(self, "_star_row"):
            return
        if not self._show_rating:
            self._name_anim.stop()
            self._name_raised = False
            self._star_row.hide()
            self._star_row.setArmed(False)
            self._star_arm_timer.stop()
            self._name_label.move(4, self._name_rest_y())
        elif self.underMouse():
            self._set_hover_rating(True)

    def set_running(self, running: bool, *, launching: bool = False):
        """Keep prep distinct from a confirmed running process (especially Steam)."""
        self.is_running = running
        self.is_launching = launching
        if running or launching:
            text = "● Launching…" if launching else "● Running"
            if self._running_dot is None:
                self._running_dot = QLabel(self)
                self._running_dot.setObjectName("runningDot")
                self._running_dot.move(7, 7)
            if self._running_dot.text() != text:
                self._running_dot.setText(text)
                self._running_dot.adjustSize()
            self._dismiss_backup_pill()
            self._running_dot.show()
            self._running_dot.raise_()
        elif self._running_dot is not None:
            self._running_dot.hide()
        if self.is_prefix_running:
            self._place_prefix_pill()
        # Playtime badge: hidden while running, back afterwards with text
        # from the current dict (tools, zero and Card details respected).
        self._sync_details()
        # Play button should not appear while the game is already running
        if hasattr(self, "_hover_overlay"):
            self._hover_overlay.set_running(running or launching)

    def set_prefix_running(self, running: bool):
        """Flip the flag the context menu reads to swap 'Run File in Prefix'
        for 'Stop Run in Prefix', and show the spinning ring badge while it
        lasts (it used to give no sign on the card at all)."""
        self.is_prefix_running = running
        if running:
            self._dismiss_backup_pill()
            if self._prefix_pill is None:
                self._prefix_pill = _PrefixRunPill(self)
            self._place_prefix_pill()
            self._prefix_pill.start()
        elif self._prefix_pill is not None:
            self._prefix_pill.stop()
        self._sync_details()      # playtime may need to step aside / come back

    def _place_prefix_pill(self):
        y = 7
        if self._running_dot is not None and not self._running_dot.isHidden():
            y += self._running_dot.height() + 4
        self._prefix_pill.move(7, y)

    def mouseDoubleClickEvent(self, event):
        if self.is_running or self.is_launching:
            return
        self.launch_requested.emit(self.game)

    def contextMenuEvent(self, event):
        # Refresh this card's game dict from the DB before building the menu.
        # Backups — from the Edit dialog's Save-Backups card, or auto-backup on
        # game exit — write ludusavi_title / last_backup / backup_location
        # straight to the DB without going through update_game_data, so the
        # card's cached dict goes stale. That previously hid "Open Saves Backup"
        # (and could misroute it) until an app restart rebuilt the cards.
        # Re-reading here keeps the menu honest without a restart.
        _fresh = _db_load_game(self.game.get("id"))
        if _fresh:
            self.game.update(_fresh)
            self._sync_details()   # the row may carry newer playtime
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags()
                            | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        # Menu-level hover corrector — keeps active action + submenu title
        # highlights tracking the cursor even while a submenu popup owns the
        # mouse grab (fast travel between submenu titles). See _MenuHoverSync.
        _MenuHoverSync(menu)

        launching = self.is_launching
        _running = self.is_running or launching

        launch_act, launch_row = _make_menu_row(menu, "play-circle",   "Launch",        disabled=_running)
        menu.addAction(launch_act)
        companion_act = companion_folder_act = None
        companion = self.game.get("companion_path") if not self.game.get("is_tool") else None
        if companion:
            label = self.game.get("companion_name") or "Companion app"
            companion_act, _ = _make_menu_row(menu, "wrench", label)
            menu.addAction(companion_act)
        force_term_act = None
        if _running:
            action_text = "Cancel launch" if launching else "Force Terminate"
            force_term_act, force_term_row = _make_menu_row(menu, "x-circle", action_text)
            menu.addAction(force_term_act)
        menu.addSeparator()
        edit_act,   edit_row   = _make_menu_row(menu, "pencil-simple", "Edit",           disabled=_running)
        menu.addAction(edit_act)
        cover_act,  cover_row  = _make_menu_row(menu, "image",         "Change Art…")
        menu.addAction(cover_act)
        # Assign Categories is meaningless on a tool card: the category
        # sidebar only filters the Library (is_tool=0), so an assignment
        # would be a silent no-op. cat_act=None keeps the handler branch
        # safe (== None never matches a menu action).
        cat_act = None
        if not self.game.get("is_tool"):
            cat_act, cat_row = _make_menu_row(menu, "tag", "Assign Categories")
            menu.addAction(cat_act)
        # Hide + Remove are appended at the END of the menu, after the Open /
        # Prefix submenus — destructive actions last.
        _is_hidden = bool(self.game.get("hidden", 0))
        hide_label = "Unhide" if _is_hidden else "Hide"
        hide_icon  = "eye"    if _is_hidden else "eye-slash"

        # Open Saves Backup — only shown when a backup folder exists on disk.
        open_bk_act = None
        _bk_title = (self.game.get("ludusavi_title") or self.game.get("name") or "").strip()
        _manual_bk = LUDUSAVI_MANUAL_BACKUPS / ludusavi_folder_name(_bk_title) if _bk_title else None
        _auto_bk   = LUDUSAVI_AUTO_BACKUPS   / ludusavi_folder_name(_bk_title) if _bk_title else None
        try:
            # An old copy filed by title alone last: it may be another game's.
            _raw_vs = sorted(raw_versions(self.game), key=lambda v: bool(v.get("read_only")))
        except (OSError, ValueError):
            _raw_vs = []
        # Custom paths backups: the folder with the game's name on it. An old
        # one filed by title alone sits in a shared folder: open that copy.
        _raw_ok = bool(_raw_vs)
        _raw_bk = (Path(_raw_vs[0]["root"]) / (_raw_vs[0]["name"] if _raw_vs[0].get("read_only") else "")
                   if _raw_vs else None)
        _bk_folder = None
        _manual_ok = bool(_manual_bk and _manual_bk.is_dir() and (_manual_bk / "mapping.yaml").exists())
        _auto_ok   = bool(_auto_bk   and _auto_bk.is_dir()   and (_auto_bk   / "mapping.yaml").exists())
        # The rewrite's own folder: games/<backup_key or id>/{manual,auto}.
        _key = str(self.game.get("backup_key") or self.game.get("id") or "")
        _own_bk = NAGO_SAVE_BACKUPS / "games" / _key if _key else None
        _own_ok = bool(_own_bk and _own_bk.is_dir()
                       and any(_own_bk.glob("*/*/mapping.yaml")))
        _raw_own = _raw_ok and not _raw_vs[0].get("read_only")
        if _own_ok and _raw_own and not (_manual_ok or _auto_ok):
            _bk_folder = _own_bk                   # both kinds, in the game's own folder
        elif _own_ok and (_raw_ok or _manual_ok or _auto_ok):
            _bk_folder = NAGO_SAVE_BACKUPS         # old and new — open gamesaves root
        elif _own_ok:
            _bk_folder = _own_bk
        elif _raw_ok and (_manual_ok or _auto_ok):
            _bk_folder = NAGO_SAVE_BACKUPS         # spread across roots — open gamesaves root
        elif _manual_ok and _auto_ok:
            _bk_folder = LUDUSAVI_BACKUPS          # both present — open root so both visible
        elif _manual_ok:
            _bk_folder = _manual_bk
        elif _auto_ok:
            _bk_folder = _auto_bk.parent           # _auto/ root
        elif _raw_ok:
            _bk_folder = _raw_bk

        # Open Game Folder — all game types
        _game_folder = _resolve_game_folder(self.game)
        open_folder_act = None

        # Resolve prefix now so we know whether to include it in the folder group
        _gt = self.game.get("game_type", "native")
        open_pfx_act = None
        del_pfx_act  = None
        _pfx         = None
        if _gt in ("proton", "gog"):
            try:
                _pfx = resolve_prefix(self.game, persist=False)
            except PrefixLookupError:
                _pfx = None

        # ── "Open" submenu — folders, store page and game log ─────
        # Styled child QMenu; title row via _make_submenu_row (native
        # addMenu() items are collapsed to 0px by _menu_stylesheet).
        def _mk_sub() -> QMenu:
            sub = QMenu(menu)
            sub.setWindowFlags(sub.windowFlags()
                               | Qt.WindowType.FramelessWindowHint
                               | Qt.WindowType.NoDropShadowWindowHint)
            sub.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            sub.setStyleSheet(_menu_stylesheet())
            return sub

        # Steam store page is COMPUTED here, never stored and never shown as a
        # field: the appid is already the entry's identity (Steam rows keep it
        # in exe_path), so a saved copy is duplicated state that can only drift
        # or go missing. Deriving at the point of use also repairs every older
        # Steam row that predates the add-time autofill and therefore had no
        # store_url at all — those silently had no Store Page entry even though
        # NAGO knew the appid. Non-Steam types are unchanged: their URL is not
        # derivable, so the stored field remains the only source.
        _store_url = (self.game.get("store_url") or "").strip()
        if _gt == "steam":
            _appid = (self.game.get("exe_path") or "").strip()
            _store_url = (f"https://store.steampowered.com/app/{_appid}/"
                          if _appid.isdigit() else "")
        open_store_act = None
        # The log stays accessible even when there are no folders or store URL.
        menu.addSeparator()
        open_sub = _mk_sub()
        if _game_folder:
            open_folder_act, _ = _make_menu_row(
                open_sub, "folder-open",
                f"{UTIL_NOUN} Folder" if self.game.get("is_tool") else "Game Folder",
                hover_sync=False)
            open_sub.addAction(open_folder_act)
        if companion:
            companion_folder_act, _ = _make_menu_row(
                open_sub, "folder-open", "Companion Folder", hover_sync=False)
            open_sub.addAction(companion_folder_act)
        # Presets you download go in here. It exists once the game has run with
        # ReShade on.
        _shade_dir = reshade_game_dir(self.game.get("steam_opti_id") or self.game["id"])
        shade_act = None
        if _shade_dir.is_dir():
            shade_act, _ = _make_menu_row(open_sub, "palette", "ReShade Folder", hover_sync=False)
            open_sub.addAction(shade_act)
        if _bk_folder:
            open_bk_act, _ = _make_menu_row(open_sub, "floppy-disk", "Saves Backup", hover_sync=False)
            open_sub.addAction(open_bk_act)
        if _store_url:
            open_store_act, _ = _make_menu_row(open_sub, "globe", "Store Page", hover_sync=False)
            open_sub.addAction(open_store_act)
        log_act, _ = _make_menu_row(open_sub, "scroll", "Game Log", hover_sync=False)
        open_sub.addAction(log_act)
        open_title_act, _ = _make_submenu_row(menu, "folder-open", "Open", open_sub)
        menu.addAction(open_title_act)

        # Prefix-tools sub-group: Run File in Prefix is shown for any
        # proton/gog game regardless of whether the prefix exists yet —
        # umu bootstraps it on first run, same as it would on a normal
        # launch. Open/Delete Prefix still require one to already exist.
        # Single row that swaps label+icon to Stop while a run is active,
        # rather than a second always-visible row (no extra information is
        # conveyed by keeping a disabled "Run" row visible underneath an
        # active "Stop" one).
        # ── "Prefix" submenu — run/open/delete, proton & gog only ─────────
        # Both of these MUST be initialised at function scope, not inside the
        # proton/gog branch: the dispatch chain after menu.exec() reads them
        # unconditionally, so a native/steam/import card would otherwise raise
        # UnboundLocalError on every right-click.
        run_pfx_act  = None
        kill_pfx_act = None
        if _gt in ("proton", "gog"):
            pfx_sub = _mk_sub()
            _pfx_there = bool(_pfx and _pfx.exists())
            # Open Prefix first: the owner's most used item here.
            if _pfx_there:
                open_pfx_act, open_pfx_row = _make_menu_row(pfx_sub, "app-window", "Open Prefix", hover_sync=False)
                pfx_sub.addAction(open_pfx_act)
            if self.is_prefix_running:
                run_pfx_act, run_pfx_row = _make_menu_row(pfx_sub, "x-circle", "Stop Run in Prefix", hover_sync=False)
            else:
                run_pfx_act, run_pfx_row = _make_menu_row(pfx_sub, "file-archive", "Run File in Prefix", hover_sync=False)
            pfx_sub.addAction(run_pfx_act)
            # "Kill Prefix Processes" — only when this prefix actually has live
            # processes NAGO isn't tracking (game exited but wine stragglers
            # remain: winedevice.exe and friends). Hidden while the entry is
            # running, because Force Terminate already kills the tree AND
            # chains the prefix sweep. Its presence is the diagnostic: if you
            # see it, something is stuck in there. Detection scan is ~5ms.
            if (not _running) and _pfx and _pfx.exists() \
                    and _count_wineprefix_processes(str(_pfx)) > 0:
                kill_pfx_act, kill_pfx_row = _make_menu_row(
                    pfx_sub, "warning", "Kill Prefix Processes", hover_sync=False)
                pfx_sub.addAction(kill_pfx_act)
            if _pfx_there:
                # Size from the background prefix measure (no walk here);
                # left off until that has measured this prefix.
                _stats = getattr(self.window(), "_prefix_stats", None)
                _pfx_b = _stats.size_of(str(_pfx)) if _stats is not None else None
                del_pfx_act, del_pfx_row = _make_menu_row(
                    pfx_sub, "x", "Delete Prefix", disabled=_running, hover_sync=False,
                    detail=_human_size(_pfx_b) if _pfx_b else "")
                pfx_sub.addAction(del_pfx_act)
            pfx_title_act, _ = _make_submenu_row(menu, "wrench", "Prefix", pfx_sub)
            menu.addAction(pfx_title_act)

        # ── Hide / Remove — destructive actions last ───────────────────────
        menu.addSeparator()
        hide_act,   hide_row   = _make_menu_row(menu, hide_icon, hide_label)
        menu.addAction(hide_act)
        menu.addSeparator()
        hist_act = None
        if not self.game.get("is_tool"):
            hist_act, _hist_row = _make_menu_row(menu, "clock", "Move to History", disabled=_running)
            menu.addAction(hist_act)
        del_act,    del_row    = _make_menu_row(menu, "trash",          "Remove",         disabled=_running)
        menu.addAction(del_act)

        self._ensure_hover_controls()
        # Show accent outline + tint while the menu is open.
        # Two entry paths:
        # 1) Overlay was visible (hover) — overlay.mousePressEvent already set
        #    the flag and called update(); nothing more needed here.
        # 2) Overlay was hidden (no prior hover) — right-click went straight to
        #    GameCard, so we must show/update the overlay ourselves.
        if not self._context_menu_open:
            self._context_menu_open = True
            self._hover_overlay.show()
            self._hover_overlay.setWindowOpacity(1.0)
            self._hover_overlay.repaint()   # repaint() flushes synchronously before exec()

        action = menu.exec(event.globalPos())

        self._context_menu_open = False
        # If the cursor is still over the card, enterEvent won't re-fire —
        # restore the hover state manually; otherwise hide the overlay and
        # lower the name / hide the star row.
        if self.underMouse():
            self._hover_overlay.fade_in()
            self._set_hover_rating(True)
        else:
            self._hover_overlay.fade_out()
            self._set_hover_rating(False)
            self._unhover()

        if action == launch_act and not _running:
            self.launch_requested.emit(self.game)
        elif shade_act and action == shade_act:
            subprocess.Popen(["xdg-open", str(_shade_dir)])
        elif companion and action in (companion_act, companion_folder_act):
            import html
            from . import companions
            from .widgets_base import NAGOMessageBox
            try:
                if action == companion_act:
                    companions.launch(companion)
                else:
                    folder = companions.app_folder(companion)
                    if not folder.is_dir():
                        raise OSError(f"Companion folder unavailable.\n{folder}")
                    subprocess.Popen(["xdg-open", str(folder)])
            except (OSError, RuntimeError, ValueError) as exc:
                NAGOMessageBox.warning(self, "Companion App", html.escape(str(exc)))
        elif force_term_act and action == force_term_act and launching == self.is_launching:
            self.force_terminate_requested.emit(self.game)
        elif kill_pfx_act and action == kill_pfx_act:
            self.kill_prefix_procs_requested.emit(self.game)
        elif action == cover_act:
            self.cover_requested.emit(self.game)
        elif cat_act and action == cat_act:
            self.categories_requested.emit(self.game)
        elif action == edit_act and not _running:
            self.edit_requested.emit(self.game)
        elif action == log_act:
            self.show_log_requested.emit(self.game)
        elif action == hide_act:
            self.hide_requested.emit(self.game)
        elif action == del_act and not _running:
            self.delete_requested.emit(self.game["id"])
        elif hist_act is not None and action == hist_act and not _running:
            self.history_requested.emit(self.game["id"])
        elif open_folder_act and action == open_folder_act:
            subprocess.Popen(["xdg-open", _game_folder])
        elif open_bk_act and action == open_bk_act:
            subprocess.Popen(["xdg-open", str(_bk_folder)])
        elif open_store_act and action == open_store_act:
            subprocess.Popen(["xdg-open", _store_url])
        elif run_pfx_act and action == run_pfx_act:
            if self.is_prefix_running:
                self.stop_prefix_run_requested.emit(self.game)
            else:
                self.run_in_prefix_requested.emit(self.game)
        elif open_pfx_act and action == open_pfx_act:
            subprocess.Popen(["xdg-open", str(_pfx)])
        elif del_pfx_act and action == del_pfx_act and not _running:
            self.delete_prefix_requested.emit(self.game)
