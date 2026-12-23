"""_LibraryGrid, the grid that lays out game cards."""

from PyQt6.QtCore import pyqtSignal, QEvent, QPoint, QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import QEnterEvent, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget

from .theme import _card_shadow_px, _SHADOW_M, _SHADOW_OY
from . import theme  # live settings: read as theme.NAME so changes are seen


class _LibraryGrid(QWidget):
    """Card grid container — uses manual absolute positioning (flow layout).

    Responsibilities:
    - Positions all GameCard widgets manually via move() in reflow().
    - Manages container height so QScrollArea knows the scroll extent.
    - Paints Gaussian shadow pixmaps behind every card in paintEvent.
    - Owns all drag logic via pure mouse tracking (no QDrag / MIME).
      Cards are display-only widgets; _LibraryGrid owns the full drag lifecycle.

    Drag design:
    - On press+move past threshold: hide source card, show floating ghost label.
    - While dragging: other cards shift to open a gap whose position is determined
      by card-center hit testing. Single source-of-truth function _gap_idx_for_pos
      is used for both layout and commit — no drift possible.
    - On release: emit reorder_requested(src_id, target_id_or_-1), restore layout.
    """

    reorder_requested = pyqtSignal(int, int)   # (src_game_id, target_game_id_or_-1)

    # Layout constants
    _PAD_X  = 24
    _PAD_Y  = 24
    _GAP_X  = 20
    _GAP_Y  = 20
    # Shadow slack: the right and bottom padding exist for card shadows.
    # A column / the last row still counts as fitting when only that
    # padding overflows, as long as at least _EDGE_MIN px of clearance is
    # left (before the scrollbar gutter on the right, the status bar at the
    # bottom). The left pad stays _PAD_X so cards line up with the page title.
    _EDGE_MIN = 8

    # Drag: minimum manhattan distance before a drag starts (matches Qt default)
    _DRAG_THRESHOLD = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        # An opaque grid lets Qt scroll existing pixels and repaint exposed strips.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._accent_color: str = "#6366f1"

        # Flow state
        self._first_index = 0
        self._cols: int = 1
        self._ordered: list = []   # list of GameCard, in display order

        # Drag state — all None/empty when no drag is active
        self._drag_src_card    = None   # GameCard being dragged
        self._drag_press_pos   = None   # QPoint where mouse was pressed (in container coords)
        self._drag_hotspot     = None   # QPoint: press pos within the source card
        self._drag_gap_idx     = None   # int: current gap insertion index (0..n-1 of non-src cards)
        self._drag_ordered_ex  = []     # _ordered minus source card
        self._ghost             = None  # QLabel used as the floating ghost

        # Auto-scroll during drag
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setInterval(30)          # 30ms tick → ~33 fps
        self._scroll_timer.timeout.connect(self._do_scroll)
        self._scroll_dir   = 0                      # -1 up, 0 none, +1 down

        # Smooth-wheel glide state (driven by NAGOSmoothScroller callbacks).
        # While True, GameCard.enterEvent skips its hover reaction so cards
        # sweeping under a stationary cursor don't ripple half-raised names.
        self._gliding = False
        # Set by LibraryPage: cancels an in-flight wheel glide the moment a
        # card drag starts, so the glide animation and the drag auto-scroll
        # timer never write the same scrollbar simultaneously.
        self._glide_cancel = None

    def _set_gliding(self, on: bool):
        """NAGOSmoothScroller callback. On glide end, re-apply hover to the
        card that ended up under the cursor (its Enter was suppressed)."""
        self._gliding = on
        if not on:
            for _c in self._ordered:
                if (_c.isVisible() and _c.underMouse()
                        and not getattr(_c, "_name_raised", False)):
                    _c._apply_hover()
                    break

    def set_accent(self, color: str):
        self._accent_color = color

    # ── Layout helpers ────────────────────────────────────────────────────────

    def _col_count(self, viewport_w: int) -> int:
        avail = viewport_w - self._PAD_X - self._EDGE_MIN
        cols  = max(1, (avail + self._GAP_X) // (theme.CARD_W + self._GAP_X))
        return int(cols)

    def _card_xy(self, idx: int, cols: int) -> tuple:
        row, col = divmod(idx, cols)
        x = self._PAD_X + col * (theme.CARD_W  + self._GAP_X)
        y = self._PAD_Y + row * (theme.CARD_H  + self._GAP_Y)
        return x, y

    def _total_height(self, n: int, cols: int) -> int:
        if n == 0:
            return self._PAD_Y * 2
        rows = (n + cols - 1) // cols
        full = self._PAD_Y + rows * (theme.CARD_H + self._GAP_Y) - self._GAP_Y + self._PAD_Y
        # Shadow slack: the bottom _PAD_Y is room for the last row's shadow.
        # When every card fits and only that padding overflows, size the
        # grid to the viewport so no scrollbar appears just to scroll a few
        # px of shadow. Once a card itself would be clipped, the full height
        # (and full bottom padding) applies as before. Viewport height comes
        # from the scroll area, not the viewport: the viewport's size is
        # stale on a page that isn't current yet.
        vp = self.parentWidget()
        sa = vp.parentWidget() if vp is not None else None
        if isinstance(sa, QScrollArea):
            vp_h = sa.height() - sa.frameWidth() * 2
            if full - self._PAD_Y + self._EDGE_MIN <= vp_h < full:
                return vp_h
        return full

    def reflow(self, ordered: list, viewport_w: int):
        """Position all visible cards. Called by LibraryPage after any
        show/hide change or resize."""
        self._ordered = ordered
        self._first_index = 0
        cols = self._col_count(viewport_w)
        self._cols = cols
        for i, card in enumerate(ordered):
            x, y = self._card_xy(i, cols)
            card.move(x, y)
            card.setVisible(True)
        self.setFixedHeight(self._total_height(len(ordered), cols))
        self.update()  # repaint shadows at new positions — move() only repaints children

    # ── Drag helpers ──────────────────────────────────────────────────────────

    def _gap_idx_for_pos(self, cursor_pos) -> int:
        """Return the gap insertion index (0 .. len(non-src cards)) for the
        given cursor position (in container coordinates).

        IMPORTANT: Hit test uses BASELINE positions (no gap) — i.e. as if all
        non-source cards were packed contiguously starting at slot 0.
        This means card positions used for hit-testing never change during a
        drag, so there is no feedback loop and no oscillation at boundaries.
        The gap is purely visual; it does not affect where the midpoints are.
        """
        ex   = self._drag_ordered_ex
        n    = len(ex)
        cols = self._cols

        if n == 0:
            return 0

        # Ghost center X/Y — cursor adjusted by hotspot so we track card center.
        # Both row and column hit tests use ghost center for consistency.
        hx = self._drag_hotspot.x() if self._drag_hotspot else theme.CARD_W // 2
        hy = self._drag_hotspot.y() if self._drag_hotspot else theme.CARD_H // 2
        cx = cursor_pos.x() - hx + theme.CARD_W // 2
        cy = cursor_pos.y() - hy + theme.CARD_H // 2

        # Baseline positions: card i sits at slot i (no gap applied)
        positions = [self._card_xy(i, cols) for i in range(n)]

        # Build row center Y values from the full grid (n+1 slots, including the
        # gap slot) so all rows are always represented even when the dragged card
        # was the only card in its row. Using only ex positions would drop that
        # row from row_ys, causing the row above to absorb all Y positions below.
        full_rows = (n + cols) // cols
        row_ys = {r: self._PAD_Y + r * (theme.CARD_H + self._GAP_Y) + theme.CARD_H // 2
                  for r in range(full_rows)}
        if not row_ys:
            return 0
        # Find which row the cursor is in by comparing against midpoints between
        # adjacent row centers — same principle as the column hit test.
        sorted_rows = sorted(row_ys.keys())
        cur_row = sorted_rows[-1]  # default: last row
        for idx, r in enumerate(sorted_rows):
            if idx + 1 < len(sorted_rows):
                next_r = sorted_rows[idx + 1]
                boundary = (row_ys[r] + row_ys[next_r]) // 2
            else:
                boundary = float("inf")
            if cy <= boundary:
                cur_row = r
                break
        row_start = cur_row * cols
        row_end   = min(row_start + cols, n)

        # Within that row, find the insertion point by comparing cursor X against
        # the midpoints between adjacent card centers. This gives each card an
        # equal-width hit zone rather than splitting on the card center itself.
        row_cards = list(range(row_start, row_end))
        if not row_cards:
            return row_end
        centers = [positions[i][0] + theme.CARD_W // 2 for i in row_cards]
        best_idx = row_end
        for j, card_cx in enumerate(centers):
            # Boundary is halfway between this card center and the next, or
            # at the card center itself for the last card in the row.
            if j + 1 < len(centers):
                boundary = (card_cx + centers[j + 1]) // 2
            else:
                boundary = card_cx
            if cx <= boundary:
                best_idx = row_cards[j]
                break

        # If the row is full (no empty trailing slots), don't allow best_idx to
        # reach row_end from within this row — that slot is the first position of
        # the next row. The user must move the cursor into the next row's Y zone
        # to trigger that insertion point.
        if best_idx == row_end and row_end == row_start + cols:
            best_idx = row_end - 1

        return best_idx

    def _apply_gap_layout(self):
        """Move non-source cards to open a gap at _drag_gap_idx."""
        if self._drag_gap_idx is None:
            return
        ex   = self._drag_ordered_ex
        n    = len(ex)
        cols = self._cols
        ins  = min(self._drag_gap_idx, n)

        self.setUpdatesEnabled(False)
        try:
            for i, card in enumerate(ex):
                slot = i if i < ins else i + 1
                x, y = self._card_xy(slot, cols)
                card.move(x, y)
            self.setFixedHeight(self._total_height(n + 1, cols))
        finally:
            self.setUpdatesEnabled(True)
        self.update()

    def _restore_layout(self):
        """Restore all cards (including source) to their normal positions."""
        if not self._ordered:
            return
        self.setUpdatesEnabled(False)
        try:
            cols = self._cols
            for i, card in enumerate(self._ordered):
                x, y = self._card_xy(i, cols)
                card.move(x, y)
            self.setFixedHeight(self._total_height(len(self._ordered), cols))
        finally:
            self.setUpdatesEnabled(True)
        self.update()

    def _make_ghost(self, src_card) -> "QLabel":
        """Grab the source card into a translucent floating QLabel ghost."""
        overlay = getattr(src_card, "_hover_overlay", None)
        restore = overlay is not None and overlay.isVisible()
        if restore:
            overlay.hide()
        snap = src_card.grab()
        if restore:
            overlay.show()

        px = QPixmap(snap.size())
        px.setDevicePixelRatio(snap.devicePixelRatioF())
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, src_card.width(), src_card.height()),
                            theme.CARD_RADIUS, theme.CARD_RADIUS)
        p.setClipPath(clip)
        p.setOpacity(0.82)
        p.drawPixmap(0, 0, snap)
        p.end()

        # Parent to the viewport so the ghost is clipped to the scroll area
        # and can't paint over the status bar or other widgets outside the grid.
        viewport = self.parent() if self.parent() else self
        ghost = QLabel(viewport)
        ghost.setPixmap(px)
        ghost.setFixedSize(src_card.size())
        ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        ghost.raise_()
        ghost.show()
        return ghost

    def _move_ghost(self, cursor_pos):
        """Position the ghost so the grab point stays under the cursor."""
        if self._ghost is None or self._drag_hotspot is None:
            return
        hx = self._drag_hotspot.x()
        hy = self._drag_hotspot.y()
        # cursor_pos is in grid coords — map to parent (viewport) coords
        parent = self._ghost.parent()
        if parent and parent is not self:
            mapped = self.mapTo(parent, cursor_pos)
            self._ghost.move(mapped.x() - hx, mapped.y() - hy)
        else:
            self._ghost.move(cursor_pos.x() - hx, cursor_pos.y() - hy)

    def _end_drag(self, commit: bool):
        """Tear down all drag state. If commit=True, emit reorder_requested."""
        src_card   = self._drag_src_card
        gap_idx    = self._drag_gap_idx
        ordered_ex = list(self._drag_ordered_ex)

        # Destroy ghost
        if self._ghost is not None:
            self._ghost.hide()
            self._ghost.deleteLater()
            self._ghost = None

        # Clear state BEFORE emitting so signal handlers see clean state
        self._drag_src_card   = None
        self._drag_press_pos  = None
        self._drag_hotspot    = None
        self._drag_gap_idx    = None
        self._drag_ordered_ex = []

        # Remove app-level event filter and stop scroll timer
        QApplication.instance().removeEventFilter(self)
        self._scroll_timer.stop()
        self._scroll_dir = 0

        # Restore layout and make source visible again
        self._restore_layout()
        if src_card is not None:
            src_card.show()

        if commit and src_card is not None:
            n         = len(ordered_ex)
            ins       = min(gap_idx, n) if gap_idx is not None else n
            target_id = ordered_ex[ins].game["id"] if ins < n else -1
            self.reorder_requested.emit(src_card.game["id"], target_id)

    # ── Mouse events ──────────────────────────────────────────────────────────

    # ── Auto-scroll helpers ──────────────────────────────────────────────────

    def _scroll_area(self):
        """Return the parent QScrollArea. Parent chain: grid → viewport → scroll."""
        p = self.parent()
        if p is None:
            return None
        p2 = p.parent()
        from PyQt6.QtWidgets import QScrollArea as _QSA
        return p2 if isinstance(p2, _QSA) else None

    def _update_scroll_dir(self, global_y: int):
        """Determine scroll direction based on cursor proximity to scroll viewport edges.
        Trigger zone = 25% of CARD_H from top or bottom of the visible viewport."""
        sa = self._scroll_area()
        if sa is None:
            self._scroll_dir = 0
            return
        vp       = sa.viewport()
        vp_top   = vp.mapToGlobal(QPoint(0, 0)).y()
        vp_bot   = vp_top + vp.height()
        zone     = max(30, theme.CARD_H // 4)   # 25% of card height, min 30px
        if global_y < vp_top + zone:
            self._scroll_dir = -1
        elif global_y > vp_bot - zone:
            self._scroll_dir = 1
        else:
            self._scroll_dir = 0

        if self._scroll_dir != 0 and not self._scroll_timer.isActive():
            self._scroll_timer.start()
        elif self._scroll_dir == 0 and self._scroll_timer.isActive():
            self._scroll_timer.stop()

    def _do_scroll(self):
        """Called by scroll timer — advances the scroll area by 20px per tick."""
        sa = self._scroll_area()
        if sa is None or self._scroll_dir == 0:
            self._scroll_timer.stop()
            return
        sb = sa.verticalScrollBar()
        sb.setValue(sb.value() + self._scroll_dir * 20)

    def eventFilter(self, obj, event):
        """App-level filter active only during a drag.
        Intercepts MouseMove and MouseButtonRelease from any widget,
        translates coordinates to container space, and forwards to our handlers.
        This is the Wayland-safe alternative to grabMouse()."""
        if self._drag_gap_idx is None:
            # Not dragging — pass everything through
            return False
        t = event.type()
        if t == QEvent.Type.MouseMove:
            # Map global cursor pos to container coordinates
            global_pos = event.globalPosition().toPoint()
            local_pos  = self.mapFromGlobal(global_pos)
            # Clamp to container bounds so sidebar / out-of-bounds cursor positions
            # don't produce negative X or Y values that break the hit test.
            clamped = QPoint(
                max(0, min(local_pos.x(), self.width()  - 1)),
                max(0, min(local_pos.y(), self.height() - 1)),
            )
            self._move_ghost(local_pos)   # ghost follows real cursor, not clamped
            new_idx = self._gap_idx_for_pos(clamped)
            if new_idx != self._drag_gap_idx:
                self._drag_gap_idx = new_idx
                self._apply_gap_layout()
            # Auto-scroll when cursor is near top/bottom of viewport
            self._update_scroll_dir(global_pos.y())
            return True   # consume — don't let the card/viewport also handle it
        if t == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.LeftButton:
                card = self._drag_src_card
                self._end_drag(commit=True)
                # Hover for a card dropped under the cursor: Qt still counts
                # the mouse as inside it, so it sends no new Enter.
                if card.rect().contains(card.mapFromGlobal(event.globalPosition().toPoint())):
                    QApplication.sendEvent(card, QEnterEvent(
                        event.position(), event.scenePosition(), event.globalPosition()))
                # Don't consume the release: Qt would think the button is still
                # down and leave hover stuck on the dropped card.
        return False

    def mousePressEvent(self, event):
        from .cards import GameCard  # late import: cards imports this module
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)

        # Find which card was pressed
        child = self.childAt(event.position().toPoint())
        # Walk up in case the click landed on an overlay/label inside the card
        card = None
        w = child
        while w is not None and w is not self:
            from PyQt6.QtWidgets import QFrame
            if isinstance(w, GameCard):
                card = w
                break
            w = w.parentWidget()

        if card is None:
            return super().mousePressEvent(event)

        # Record press — drag starts in mouseMoveEvent after threshold
        self._drag_src_card  = card
        self._drag_press_pos = event.position().toPoint()
        self._drag_hotspot   = event.position().toPoint() - card.pos()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_src_card is None:
            return super().mouseMoveEvent(event)

        pos = event.position().toPoint()

        # ── Drag not yet started — check threshold ────────────────────────
        if self._drag_gap_idx is None:
            if (pos - self._drag_press_pos).manhattanLength() < self._DRAG_THRESHOLD:
                return
            # Threshold crossed — start the drag
            # Kill any in-flight wheel glide first: its animation and the
            # drag auto-scroll timer must never co-write the scrollbar.
            if self._glide_cancel is not None:
                self._glide_cancel()
            src = self._drag_src_card
            self._drag_ordered_ex = [c for c in self._ordered
                                     if c.game["id"] != src.game["id"]]
            self._drag_gap_idx    = 0   # initialise before first gap calculation

            # Hide source card, build ghost
            src.hide()
            self._ghost = self._make_ghost(src)
            # Qt sends no Leave to a card hidden while the button is down, so
            # its hover would outlive the drag. _end_drag puts it back.
            QApplication.sendEvent(src, QEvent(QEvent.Type.Leave))
            self._move_ghost(pos)

            # Compute initial gap — pass 0 as current_ins (no gap yet)
            self._drag_gap_idx = self._gap_idx_for_pos(pos)
            self._apply_gap_layout()

            # Install app-level event filter so MouseMove/Release reach us
            # even when the cursor is over child widgets or outside the scroll area.
            # This works on Wayland (grabMouse does not).
            QApplication.instance().installEventFilter(self)
            return

        # ── Drag in progress ──────────────────────────────────────────────
        self._move_ghost(pos)

        # Pass current gap as current_ins so hit-test uses actual card positions
        new_idx = self._gap_idx_for_pos(pos)
        if new_idx != self._drag_gap_idx:
            self._drag_gap_idx = new_idx
            self._apply_gap_layout()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)

        if self._drag_src_card is None:
            return super().mouseReleaseEvent(event)

        drag_was_active = self._drag_gap_idx is not None
        self._end_drag(commit=drag_was_active)
        event.accept()

    # ── Paint ─────────────────────────────────────────────────────────────────

    def paintEvent(self, event):
        super().paintEvent(event)
        shadow = _card_shadow_px()
        m      = _SHADOW_M
        dirty  = event.rect()
        p      = QPainter(self)
        p.fillRect(dirty, self.palette().window())
        cards = self._ordered
        if self._drag_gap_idx is None:
            # During a drag, cards can move independently of their list index.
            stride = theme.CARD_H + self._GAP_Y
            first = (dirty.top() - self._PAD_Y - m - _SHADOW_OY) // stride
            stop = (dirty.bottom() - self._PAD_Y + m) // stride + 1
            offset = self._first_index
            cards = cards[max(0, first * self._cols - offset):max(0, stop * self._cols - offset)]
        for card in cards:
            if card.isVisible():
                geo = card.geometry()
                # Only draw shadows intersecting the dirty region — during a
                # scroll Qt blits the moved area and asks only for the exposed
                # strip, so repaint cost stays proportional to what's on screen
                # rather than library size. Full-container update() calls
                # (reflow / drag gap / restore) pass a full-size dirty rect,
                # so every shadow still draws in those paths.
                # Rect matches the shadow pixmap's logical extents exactly:
                # width + 2m, height + 2m + downward offset (_SHADOW_OY tail).
                if QRect(geo.x() - m, geo.y() - m,
                         geo.width() + m * 2,
                         geo.height() + m * 2 + _SHADOW_OY).intersects(dirty):
                    p.drawPixmap(geo.x() - m, geo.y() - m, shadow)
        p.end()
