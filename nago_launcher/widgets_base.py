"""Base UI pieces: NAGO dialog base and message box, Qt style, smooth scrolling, checkbox, small labels."""

import os

from PyQt6.QtCore import (
    pyqtSignal, QEasingCurve, QEvent, QObject, QPoint, QPointF, QPropertyAnimation,
    QRectF, QSize, Qt, QTimer, QVariantAnimation,
)
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPalette, QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox, QProxyStyle,
    QPushButton, QScrollArea, QSizeGrip, QSizePolicy, QSlider, QStyle, QVBoxLayout,
    QWidget,
)

from .config import merge_save_config, read_config
from .assets import PH
from .theme import _current_theme, _light_tint, _on_accent, _t, _tint, DARK_TOKENS, LIGHT_TOKENS
from .icons import _load_phosphor_font, _ph_family, ph_label


# ── NAGO styled message box ────────────────────────────────────────────────────
class _ScrimOverlay(QWidget):
    """Semi-transparent dim layer painted over a dialog's parent window so the
    foreground dialog reads as clearly separated from what's behind it.

    Created per open _NAGODialog and torn down when the dialog closes. Nesting
    works for free: a dialog opened over another dialog dims that dialog, which
    is itself already dimming the window behind it — so main -> Edit -> Restore
    each visibly recedes instead of blending into one dark mass.

    When the host is itself a _NAGODialog, the caller insets this overlay by the
    host's shadow margin and passes that body radius, so the fill lands only on
    the solid rounded panel and never paints over (and hard-cuts) the host's
    soft drop-shadow. Full-screen hosts (the main window) use a plain rect."""

    def __init__(self, host, alpha, radius=0):
        super().__init__(host)
        self._alpha  = alpha
        self._radius = radius
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def paintEvent(self, _event):
        p = QPainter(self)
        col = QColor(0, 0, 0, self._alpha)
        if self._radius > 0:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(self.rect()), self._radius, self._radius)
        else:
            p.fillRect(self.rect(), col)
        p.end()


def fit_wrapped_labels(dialog, labels) -> None:
    """Give each word-wrapped label the height its text needs at the width it
    got, then refit the dialog. Qt sizes a window from a wrapping label's
    size hint, a guess made before the label's real width is known; with a
    larger system font the guess comes up a line short and the text clips.
    Call once the dialog is shown (widths are real then)."""
    lay = dialog.layout()
    if lay is not None:
        lay.activate()
    grew = False
    for lbl in labels:
        try:
            if not lbl.isVisible() or not lbl.wordWrap():
                continue
            need = lbl.heightForWidth(lbl.width())
        except RuntimeError:
            continue
        if need > lbl.height():
            lbl.setMinimumHeight(need)
            grew = True
    if grew:
        dialog.adjustSize()
    elif lay is not None and lay.hasHeightForWidth():
        # The opposite miss: Qt guessed a narrower wrap than the dialog's
        # minimum width gives, so the window came out too tall and the
        # spare height showed up as gaps around the text. Shrink to fit.
        h = lay.totalHeightForWidth(dialog.width())
        if 0 < h < dialog.height():
            dialog.resize(dialog.width(), h)


def _nago_window():
    """The window a message belongs over: the open dialog, else the main
    window. None before the main window is up or while it's in the tray."""
    top = QApplication.activeModalWidget()
    if top is not None and top.isVisible():
        return top
    return next((w for w in QApplication.topLevelWidgets()
                 if isinstance(w, QMainWindow) and w.isVisible()), None)


class _NAGODialog(QDialog):
    """Base class for all NAGO dialogs — adds a painted drop shadow and dragging."""
    _SHADOW = 12
    _SCRIM_ALPHA = 128            # ~50% black behind the dialog; tune here

    def __init__(self, parent=None):
        # Without a parent the desktop doesn't know it belongs to NAGO, and may
        # open it on another monitor.
        super().__init__(parent if parent is not None else _nago_window())
        self._scrim = None

    def _show_scrim(self):
        """Dim the parent window while this dialog is open. No-op without a
        parent (nothing to dim). Idempotent.

        Over a _NAGODialog host, inset by the host's shadow margin and round to
        the body radius so the fill sits only on the solid panel — never over
        the host's soft drop-shadow, which a full-rect flat fill would hard-cut."""
        if self._scrim is not None:
            return
        par  = self.parent()
        host = par.window() if par is not None else None
        if host is None:
            return
        if isinstance(host, _NAGODialog):
            s      = host._SHADOW
            rect   = host.rect().adjusted(s, s, -s, -s)
            radius = 12                      # matches #dialogRoot border-radius
        else:
            rect   = host.rect()
            radius = 0
        scrim = _ScrimOverlay(host, self._SCRIM_ALPHA, radius)
        scrim.setGeometry(rect)
        scrim.raise_()
        scrim.show()
        self._scrim = scrim

    def _hide_scrim(self):
        if self._scrim is None:
            return
        try:
            self._scrim.hide()
            self._scrim.deleteLater()
        except Exception:
            pass
        self._scrim = None

    def showEvent(self, e):
        super().showEvent(e)
        if getattr(self, "_wrap_labels", None):
            fit_wrapped_labels(self, self._wrap_labels)
            # Again once the first layout pass has settled the widths.
            QTimer.singleShot(0, lambda: fit_wrapped_labels(self, self._wrap_labels))

    def exec(self):
        """Run the modal loop, then schedule self-destruction.

        Dialogs are created with a Qt parent (the main window), so once the
        Python reference drops they'd otherwise linger as C++ children of the
        main window forever — accumulating across a session and progressively
        slowing event/style propagation through the growing tree.

        We schedule deleteLater() via a zero-delay timer rather than calling it
        inline so that the caller's synchronous post-exec reads (result_data,
        result_label(), selected_ids(), etc.) still see a live object — those
        run before the event loop gets a chance to process the deletion.

        The scrim is shown/torn down around the modal loop here rather than in
        showEvent, because some subclasses (GameDialog, CoverPickerDialog)
        override showEvent without chaining super(); exec() is defined only on
        this base and is the reliable hook for every modal NAGO dialog.
        """
        self._show_scrim()
        try:
            result = super().exec()
        finally:
            self._hide_scrim()
        QTimer.singleShot(0, self.deleteLater)
        return result

    @staticmethod
    def _is_interactive(widget) -> bool:
        from .combos import NAGOComboBox  # late import: combos imports this module
        return isinstance(widget, (QPushButton, QLineEdit, QComboBox, QSlider, QScrollArea, QListWidget,
                                   NAGOComboBox, NAGOCheckBox))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            # Walk up the tree — if any ancestor up to the dialog is interactive, don't drag
            widget = child
            interactive = False
            while widget and widget is not self:
                if self._is_interactive(widget):
                    interactive = True
                    break
                widget = widget.parent()
            if not interactive:
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemMove()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        s = self._SHADOW
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        inner = QRectF(self.rect()).adjusted(s, s, -s, -s)
        # Clip to margin area only so shadow never overlaps dialogRoot
        clip = QPainterPath()
        clip.addRect(QRectF(self.rect()))
        cut = QPainterPath()
        cut.addRoundedRect(inner, 12, 12)
        painter.setClipPath(clip.subtracted(cut))
        # Rings: i=1 is closest to dialogRoot (darkest), i=s is outermost (lightest)
        for i in range(1, s + 1):
            alpha = int(25 * (1 - i / s) ** 1.5)
            sr = inner.adjusted(-i, -i, i, i)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(sr, 12 + i * 0.5, 12 + i * 0.5)
        painter.end()


class _ResizableDialog(_NAGODialog):
    """Remember dialog dimensions while preserving existing profile formats."""

    def _setup_resize(self, key, width, height, *, pair=False):
        self._size_key = key
        self._size_pair = pair
        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)
        saved = read_config(key)
        try:
            if pair and isinstance(saved, list) and len(saved) == 2:
                width, height = (max(self.minimumWidth(), int(saved[0])),
                                 max(self.minimumHeight(), int(saved[1])))
            elif not pair and isinstance(saved, dict):
                w, h = int(saved.get("width", 0)), int(saved.get("height", 0))
                if w >= self.minimumWidth() and h >= self.minimumHeight():
                    width, height = w, h
        except (ValueError, TypeError, OverflowError):
            pass  # Keep both defaults for malformed profile entries.
        self.resize(min(width, self.maximumWidth()), min(height, self.maximumHeight()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_grip"):
            # Keep the system resize handle just inside the shadow.
            self._grip.move(self.width() - self._SHADOW - self._grip.width(),
                            self.height() - self._SHADOW - self._grip.height())
            self._grip.raise_()

    def done(self, result):
        from .logs import _NAGOLog

        size = ([self.width(), self.height()] if self._size_pair else
                {"width": self.width(), "height": self.height()})
        try:
            merge_save_config({self._size_key: size})
        except Exception as exc:
            _NAGOLog.session(f"[warn] could not save {self._size_key} size: {exc}")
        super().done(result)


class NAGOHoldButton(QPushButton):
    """Press and hold to confirm a destructive action. The button fills from
    left to right in red over HOLD_MS; letting go early empties it at once
    and nothing happens, so every attempt starts from zero. Only a completed hold emits clicked, so callers connect
    clicked as usual. setHoldRequired(False) makes it a normal click button.

    Space works the same as the mouse. autoDefault is off on purpose: a
    QDialog clicks its auto-default button on Enter, which would skip the
    hold entirely."""

    HOLD_MS = 1000

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self._text = text
        self._hold = True
        self._progress = 0.0
        self._done = False
        self.setAutoDefault(False)
        self.setDefault(False)
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(self._on_value)
        self._anim.finished.connect(self._on_finished)
        self.setHoldRequired(True)

    def setHoldRequired(self, on: bool):
        self._hold = bool(on)
        self.setText(f"Hold to {self._text}" if self._hold else self._text)
        self.setToolTip(f"Press and hold to {self._text.lower()}" if self._hold else "")
        self._reset()

    def holdRequired(self) -> bool:
        return self._hold

    def _reset(self):
        self._anim.stop()
        self._progress, self._done = 0.0, False
        self.update()

    def _on_value(self, v):
        self._progress = float(v)
        self.update()

    def _run(self, target: float, ms: int):
        start = self._progress
        self._anim.stop()
        # Setting values on a stopped animation makes Qt emit valueChanged
        # for its old position. After a finished drain that position is the
        # end, so setEndValue(1.0) reported 100% and the next press deleted
        # instantly. Read the start first and mute the setup.
        self._anim.blockSignals(True)
        self._anim.setStartValue(start)
        self._anim.setEndValue(target)
        self._anim.setDuration(max(1, int(ms * abs(target - start))))
        self._anim.setEasingCurve(QEasingCurve.Type.Linear)
        self._anim.blockSignals(False)
        self._progress = start
        self._anim.start()

    def _start(self):
        if not self._done:
            self.setDown(True)
            self._run(1.0, self.HOLD_MS)

    def _stop(self):
        self.setDown(False)
        if not self._done:
            # Owner's call: letting go resets to empty, no drain animation.
            self._anim.stop()
            self._progress = 0.0
            self.update()

    def _on_finished(self):
        # isDown: only a hold still in progress may confirm, whatever the
        # animation reports.
        if self._progress >= 1.0 and not self._done and self.isDown():
            self._done = True
            self.setDown(False)
            self.click()                     # emits clicked; no mouse events
            QTimer.singleShot(400, self._reset)

    def mousePressEvent(self, e):
        if self._hold and e.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._start()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        if self._hold and e.button() == Qt.MouseButton.LeftButton:
            self._stop()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):
        if self._hold and e.key() == Qt.Key.Key_Space:
            if not e.isAutoRepeat():
                self._start()
            e.accept()
            return
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if self._hold and e.key() == Qt.Key.Key_Space:
            if not e.isAutoRepeat():
                self._stop()
            e.accept()
            return
        super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        if self._hold:
            self._stop()
        super().focusOutEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if not (self._hold and self._progress > 0):
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(r, 8, 8)
        p.setClipPath(clip)
        fill = QRectF(r.left(), r.top(), r.width() * self._progress, r.height())
        p.fillRect(fill, QColor(239, 68, 68, 150))    # #ef4444, the danger red
        # The danger label is red too and vanished into the fill: over the
        # filled part, draw it again in white.
        p.setClipRect(fill)
        p.setPen(QColor("#ffffff"))
        p.setFont(self.font())
        p.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class NAGOMessageBox(_NAGODialog):
    """Styled replacement for QMessageBox — matches NAGO's dark theme."""

    # Icon characters from Phosphor font — loaded after font init
    _ICONS = {
        "warning":  ("warning",       "#f59e0b"),
        "critical": ("warning-circle", "#ef4444"),
        "info":     ("info",           "#7b84f0"),
        "question": ("question",       "#7b84f0"),
    }

    def __init__(self, kind: str, title: str, message: str, parent=None,
                 buttons=("OK",), default_button="OK", checkbox_label: str = "",
                 hold_buttons=()):
        """checkbox_label: when non-empty, renders a NAGOCheckBox above the
        button row and exposes its state via checkbox_checked(). Added for
        "Don't ask again" on the NW.js runtime-unavailable prompt; opt-in and
        default off, so every existing call site is unaffected."""
        super().__init__(parent)
        self._result = default_button
        self._checkbox = None
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumWidth(460 + self._SHADOW * 2)   # 15px text: 360 wrapped into a column
        self.setMaximumWidth(520 + self._SHADOW * 2)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)

        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        vbox = QVBoxLayout(root)
        vbox.setContentsMargins(24, 20, 24, 20)
        vbox.setSpacing(16)

        # ── Title bar ──────────────────────────────────────────────────────
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        icon_name, icon_color = self._ICONS.get(kind, self._ICONS["info"])
        icon_lbl = ph_label(icon_name, 20, icon_color)
        title_lbl = QLabel(title)
        title_lbl.setObjectName("msgBoxTitle")
        title_row.addWidget(icon_lbl)
        title_row.addWidget(title_lbl)
        title_row.addStretch()
        vbox.addLayout(title_row)

        # ── Message ────────────────────────────────────────────────────────
        msg_lbl = QLabel(message)
        msg_lbl.setWordWrap(True)
        msg_lbl.setObjectName("msgBoxMessage")
        msg_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        vbox.addWidget(msg_lbl)
        self._wrap_labels = [msg_lbl]

        # ── Buttons ────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()
        for label in buttons:
            # hold_buttons: press-and-hold to confirm (deleting prefixes,
            # backups, permanent deletes). result_label() is still `label`.
            btn = NAGOHoldButton(label) if label in hold_buttons else QPushButton(label)
            if label in hold_buttons:
                btn.setObjectName("danger")
            elif label == default_button:
                btn.setObjectName("primary")
                btn.setDefault(True)
            else:
                btn.setObjectName("secondary")
            btn.clicked.connect(lambda checked, l=label: self._on_click(l))
            btn_row.addWidget(btn)
        if checkbox_label:
            # Inserted BEFORE the button row so it reads as a qualifier on the
            # choice rather than an afterthought below it.
            self._checkbox = NAGOCheckBox(checkbox_label)
            self._checkbox._label_px, self._checkbox._desc_px = 15, 14   # as the message
            vbox.addWidget(self._checkbox)
        vbox.addLayout(btn_row)

    def checkbox_checked(self) -> bool:
        """State of the optional checkbox; False when none was requested."""
        return bool(self._checkbox is not None and self._checkbox.isChecked())

    def _on_click(self, label: str):
        self._result = label
        self.accept()

    def result_label(self) -> str:
        return self._result

    # ── Static convenience methods — drop-in replacements for QMessageBox ──


    @staticmethod
    def warning(parent, title: str, message: str) -> None:
        dlg = NAGOMessageBox("warning", title, message, parent)
        dlg.exec()

    @staticmethod
    def critical(parent, title: str, message: str) -> None:
        dlg = NAGOMessageBox("critical", title, message, parent)
        dlg.exec()


    @staticmethod
    def confirm_delete(parent, title: str, message: str, verb: str = "Delete") -> bool:
        """Destructive yes/no: the yes button must be held (NAGOHoldButton)."""
        dlg = NAGOMessageBox("warning", title, message, parent,
                             buttons=(verb, "Cancel"), default_button="Cancel",
                             hold_buttons=(verb,))
        dlg.exec()
        return dlg.result_label() == verb

    @staticmethod
    def question(parent, title: str, message: str,
                 buttons=None, default_button=None) -> "QMessageBox.StandardButton":
        """Returns QMessageBox.StandardButton.Yes or .No for drop-in compatibility."""
        dlg = NAGOMessageBox("question", title, message, parent,
                             buttons=("Yes", "No"), default_button="No")
        dlg.exec()
        if dlg.result_label() == "Yes":
            return QMessageBox.StandardButton.Yes
        return QMessageBox.StandardButton.No


class NAGOStyle(QProxyStyle):
    """
    QProxyStyle subclass that draws QCheckBox indicators using the Phosphor
    check icon instead of the platform default or a pre-generated PNG file.
    Everything else delegates to the base Fusion style unchanged.
    """

    _check_px: "dict[str, QPixmap]" = {}  # by colour, cached at class level

    @classmethod
    def _checkmark(cls, color: str) -> "QPixmap":
        """Return the cached checkmark pixmap, rendering it on first call."""
        if color in cls._check_px:
            return cls._check_px[color]
        _load_phosphor_font()
        family = _ph_family()
        if not family:
            return QPixmap()  # null — don't cache, allow retry
        # Render directly to QPixmap — skip QIcon to avoid size registration issues
        size = 16
        canvas = size * 4
        px = QPixmap(canvas, canvas)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont(family)
        font.setPixelSize(canvas)
        p.setFont(font)
        p.setPen(QColor(color))
        p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, chr(PH["check"]))
        p.end()
        cls._check_px[color] = px.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation
        )
        return cls._check_px[color]

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            rect = option.rect
            state = option.state

            checked      = bool(state & QStyle.StateFlag.State_On)
            hovered      = bool(state & QStyle.StateFlag.State_MouseOver)
            enabled      = bool(state & QStyle.StateFlag.State_Enabled)
            indeterminate = bool(state & QStyle.StateFlag.State_NoChange)

            # ── Background & border ───────────────────────────────────────
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            if not enabled:
                _theme = _current_theme()
                bg     = QColor(_t(DARK_TOKENS["__T_INPUT_DIS_BG__"], LIGHT_TOKENS["__T_INPUT_DIS_BG__"]))
                border = QColor(_light_tint("#d2d2d9")) if _theme == "light" else QColor(_tint("#3d3d42"))
            elif checked or indeterminate:
                app    = QApplication.instance()
                accent = (app.property("nagoAccent") or "#6366f1") if app else "#6366f1"
                bg     = QColor(accent).lighter(115) if hovered else QColor(accent)
                border = bg
            elif hovered:
                _theme  = _current_theme()
                app     = QApplication.instance()
                accent2 = (app.property("nagoAccent2") or "#818cf8") if app else "#818cf8"
                bg      = QColor(_light_tint("#e8e8ec")) if _theme == "light" else QColor(_tint("#3d3d42"))
                border  = QColor(accent2)
            else:
                _theme = _current_theme()
                bg     = QColor(_light_tint("#ffffff")) if _theme == "light" else QColor(_tint("#2d2d32"))
                border = QColor(_light_tint("#c4c4cf")) if _theme == "light" else QColor(_tint("#505058"))

            painter.setPen(QPen(border, 1.5))
            painter.setBrush(QBrush(bg))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 5, 5)

            # ── Checkmark glyph ───────────────────────────────────────────
            if checked or indeterminate:
                app = QApplication.instance()
                on_accent = (app.property("nagoOnAccent") if app else None) or "#ffffff"
                px = self._checkmark(on_accent if enabled else "#ffffff")
                if not px.isNull():
                    cx = rect.x() + (rect.width()  - px.width())  // 2
                    cy = rect.y() + (rect.height() - px.height()) // 2
                    painter.drawPixmap(cx, cy, px)

            painter.restore()
            return

        super().drawPrimitive(element, option, painter, widget)

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        # LOAD-BEARING for the custom tooltips: Qt's internal tooltip
        # scheduler uses this hint to decide when to deliver QEvent.ToolTip
        # itself (and handles the warm/asleep instant-reshow window via
        # SH_ToolTip_FallAsleepDelay, default 2s). NAGOToolTipFilter shows
        # immediately on event receipt, so this value IS the tooltip delay.
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return 400
        # Snappy submenu behavior. Base styles (esp. KDE/Breeze-influenced
        # setups) use sloppy-close timeouts up to ~1s so diagonal travel
        # toward a submenu doesn't close it — on NAGO's compact context
        # menus that reads as lag when hovering away. 100ms keeps close-on-
        # hover-away near-instant; the popup delay match keeps open equally
        # quick. Trade-off: very fast diagonal travel into a submenu can
        # occasionally close it mid-flight.
        if hint == QStyle.StyleHint.SH_Menu_SubMenuSloppyCloseTimeout:
            return 100
        if hint == QStyle.StyleHint.SH_Menu_SubMenuPopupDelay:
            return 100
        return super().styleHint(hint, option, widget, returnData)


class NAGOSmoothScroller(QObject):
    """Smooth mouse-wheel scrolling for a QScrollArea.

    Event filter on the scroll area's viewport. Intercepts wheel events
    that carry only angleDelta (physical mouse wheels) and glides the
    vertical scrollbar to the target with a short OutQuad animation
    (_DURATION_MS).

    Deliberately NOT smoothed:
    - Touchpad input (non-null pixelDelta): already pixel-smooth on
      Wayland — animating it would double-smooth into floaty lag.
    - Scrolling while `blocked()` is True (card drag active): the grid's
      drag auto-scroll timer writes the scrollbar directly; two writers
      on one scrollbar jitter. Native instant wheel applies instead.

    Per-tick distance matches Qt's native wheel math
    (wheelScrollLines × singleStep per 120 units) — this changes only
    smoothness, never scroll speed. A float accumulator keeps hi-res
    wheels (angleDelta < 120 per event) from losing sub-step remainders.

    Accumulate ticks in the same direction. On reversal, discard untraveled
    distance and start from the visible position.

    `on_glide_changed(bool)` fires True when a glide starts and False
    when it finishes or is cancelled — the grid uses it to suppress
    card hover churn while content sweeps under the cursor.
    """

    _DURATION_MS = 110

    def __init__(self, scroll_area, blocked=None, on_glide_changed=None):
        super().__init__(scroll_area)
        self._sa = scroll_area
        self._blocked = blocked or (lambda: False)
        self._on_glide = on_glide_changed or (lambda on: None)
        self._acc = 0.0          # sub-step remainder for hi-res wheels
        self._gliding = False
        self._enabled = True
        # NAGO_GLIDE_MS overrides the glide time (30–600 ms) for tuning the
        # feel on real hardware. Unset or invalid → _DURATION_MS.
        dur = self._DURATION_MS
        _raw = os.environ.get("NAGO_GLIDE_MS", "").strip()
        if _raw:
            try:
                dur = max(30, min(600, int(_raw)))
                if not getattr(NAGOSmoothScroller, "_env_logged", False):
                    NAGOSmoothScroller._env_logged = True
                    print(f"[scroll] NAGO_GLIDE_MS={dur}", flush=True)
            except ValueError:
                print(f"[scroll] NAGO_GLIDE_MS={_raw!r} ignored (not a number)",
                      flush=True)
        bar = scroll_area.verticalScrollBar()
        self._anim = QPropertyAnimation(bar, b"value", self)
        self._anim.setDuration(dur)
        self._anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._anim.finished.connect(self._on_finished)
        bar.sliderPressed.connect(self.cancel)
        scroll_area.viewport().installEventFilter(self)

    @property
    def enabled(self):
        return self._enabled

    @enabled.setter
    def enabled(self, value):
        self._enabled = value
        if not value:
            self.cancel()

    def eventFilter(self, obj, ev):
        if ev.type() != QEvent.Type.Wheel:
            return False
        if not self.enabled:
            return False          # feature off — native instant scroll
        if not ev.pixelDelta().isNull():
            self.cancel()
            return False          # touchpad — native pixel-smooth path
        dy = ev.angleDelta().y()
        if dy == 0:
            return False          # horizontal wheel — not ours
        bar = self._sa.verticalScrollBar()
        if self._blocked() or bar.isSliderDown():
            self.cancel()
            return False
        step = QApplication.wheelScrollLines() * max(1, bar.singleStep())
        delta = -dy * step / 120.0
        current = bar.value()
        remaining = self._anim.endValue() - current if self._gliding else 0
        if remaining * delta < 0:
            remaining = 0
            self._acc = 0.0
        self._acc += delta
        move = int(self._acc)
        self._acc -= move
        target = max(bar.minimum(), min(bar.maximum(), current + remaining + move))
        if target == current:
            self._anim.stop()
            self._on_finished()
            return True
        if self._gliding and target == current + remaining:
            return True  # A fractional tick or a clamped target needs no restart.
        self._anim.stop()
        self._anim.setStartValue(current)
        self._anim.setEndValue(target)
        if not self._gliding:
            self._gliding = True
            self._on_glide(True)
        self._anim.start()
        return True

    def cancel(self):
        """Stop any in-flight glide immediately (called on drag start)."""
        if self._anim.state() == QPropertyAnimation.State.Running:
            self._anim.stop()
        self._acc = 0.0
        self._on_finished()

    def _on_finished(self):
        if self._gliding:
            self._gliding = False
            self._on_glide(False)


class NAGOCheckBox(QWidget):
    """
    Custom checkbox that draws itself entirely via paintEvent.
    KDE (and any other DE) cannot override paintEvent, so this works
    identically on every Linux desktop environment.
    Emits stateChanged(bool) and supports isChecked() / setChecked().
    """

    stateChanged = pyqtSignal(bool)
    toggled      = pyqtSignal(bool)  # alias — same semantics as QCheckBox.toggled

    def __init__(self, label: str = "", parent=None):
        super().__init__(parent)
        self._checked = False
        self._hovered = False
        self._label   = label
        self._box     = 18          # indicator size px
        self._spacing = 6           # gap between box and label
        self._pin_w   = 0           # 0 = size to the label (see setPinnedWidth)
        # Switch mode (setSwitch) — Edit dialog only. Paints a sliding toggle
        # instead of the box, with an optional one-line description under the
        # label. `inverted` flips only what is DRAWN: the no_* sync boxes keep
        # their stored meaning ("checked = disable esync") while the switch
        # reads positively ("on = esync in use"). isChecked()/setChecked() and
        # the toggled signal are untouched, so every caller and the save path
        # keep working on the underlying value.
        self._switch   = False
        self._desc     = ""
        self._inverted = False
        self._danger   = False      # red when on (destructive choices)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self._update_size()

    def setSwitch(self, desc: str = "", inverted: bool = False, label: str | None = None):
        """Draw as a switch with an optional description line under the label."""
        self._switch   = True
        self._desc     = desc or ""
        self._inverted = bool(inverted)
        self._pin_w    = 0
        self.setMaximumWidth(16777215)
        if label is not None:
            self._label = label
        self._update_size()
        self.updateGeometry()
        self.update()

    def setDescription(self, desc: str):
        self._desc = desc or ""
        self._update_size()
        self.updateGeometry()
        self.update()

    # ── public API (drop-in for QCheckBox) ───────────────────────────────────
    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, value: bool):
        if self._checked != value:
            self._checked = value
            self.stateChanged.emit(self._checked)
            self.toggled.emit(self._checked)
            self.update()

    def toggle(self):
        self.setChecked(not self._checked)

    def text(self) -> str:
        return self._label

    def setText(self, text: str):
        self._label = text
        self._update_size()
        self.update()

    # ── sizing ────────────────────────────────────────────────────────────────
    def setPinnedWidth(self, width: int):
        """Pin the width so it survives _update_size(), for column alignment.

        A plain setFixedWidth() does NOT stick on this class. changeEvent
        re-runs _update_size on every style polish, font change and — the one
        that bites — every setEnabled() call, and setMinimumSize() there resets
        the minimum straight back to the label's natural hint. A caller pinning
        a column width would see it hold at construction and silently collapse
        the moment anything touched the widget. Pass 0 to go back to sizing on
        the label."""
        self._pin_w = int(width or 0)
        self._update_size()
        self.updateGeometry()

    def _update_size(self):
        hint = self.sizeHint()
        if getattr(self, "_switch", False):
            # Grid cells decide the width; text elides rather than forcing
            # the column wider than the pane.
            self.setMinimumSize(QSize(self._SW_W + 40, hint.height()))
            self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            return
        if self._pin_w:
            self.setFixedWidth(self._pin_w)
            self.setMinimumHeight(hint.height())
        else:
            self.setMinimumSize(hint)
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)

    # Switch geometry (px) — matches the approved Edit-dialog design.
    _SW_W, _SW_H, _SW_KNOB, _SW_GAP = 38, 22, 16, 12
    # Every switch row is at least this tall — the height of a dropdown — so
    # rows of switches have the same rhythm on every page, with or without a
    # description line. The switch is painted centred in the extra room.
    _SW_ROW_H = 34
    # Per instance where a window needs bigger text (dialogs use tooltip
    # size, 15/14) or paths whose END matters (ElideMiddle keeps the folder
    # name visible instead of cutting a long path after its first parts).
    _label_px = 14
    _desc_px = 13         # MIN_TEXT_PX: no smaller anywhere
    _desc_elide = Qt.TextElideMode.ElideRight

    def _switch_content_h(self) -> int:
        th = 20
        if self._desc:
            th += 1 + QFontMetrics(self._switch_fonts()[1]).height()
        return max(self._SW_H + 2, th)

    def _switch_fonts(self):
        f1 = QFont(self.font())
        f1.setPixelSize(self._label_px)
        f1.setWeight(QFont.Weight.Medium)
        f2 = QFont(self.font())
        f2.setPixelSize(self._desc_px)
        return f1, f2

    def sizeHint(self):
        if getattr(self, "_switch", False):
            f1, f2 = self._switch_fonts()
            m1, m2 = QFontMetrics(f1), QFontMetrics(f2)
            tw = m1.horizontalAdvance(self._label)
            if self._desc:
                tw = max(tw, m2.horizontalAdvance(self._desc))
            return QSize(self._SW_W + self._SW_GAP + tw + 4,
                         max(self._SW_ROW_H, self._switch_content_h()))
        fm = self.fontMetrics()
        w = self._box + self._spacing + fm.horizontalAdvance(self._label) + 4
        h = max(self._box, fm.height()) + 8
        return QSize(w, h)

    # ── events ────────────────────────────────────────────────────────────────
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle()

    def enterEvent(self, event):
        self._hovered = True
        self.update()

    def leaveEvent(self, event):
        self._hovered = False
        self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        self._update_size()
        self.update()

    # ── painting ──────────────────────────────────────────────────────────────
    def _paint_switch(self, p, accent, accent2):
        on = self._checked != self._inverted
        en = self.isEnabled()
        lt = _current_theme() == "light"
        if getattr(self, "sw_centred", True):
            p.translate(0, max(0, (self.height() - self._switch_content_h()) // 2))
        tr = QRectF(0.5, 1.5, self._SW_W - 1, self._SW_H - 1)
        if on:
            track = QColor(accent2 if (self._hovered and en) else accent)
        else:
            track = QColor(_light_tint("#b6b6c0") if lt else _tint("#3a3a40"))
            if self._hovered and en:
                track = QColor(_light_tint("#a6a6b1") if lt else _tint("#45454c"))
        if not en:
            track.setAlphaF(0.45)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(tr, self._SW_H / 2, self._SW_H / 2)
        k = self._SW_KNOB
        kx = (self._SW_W - k - 3) if on else 3
        knob = QColor("#ffffff") if on else QColor("#ffffff" if lt else _tint("#d4d4d8"))
        if not en:
            knob.setAlphaF(0.6)
        p.setBrush(knob)
        p.drawEllipse(QRectF(kx, 1 + (self._SW_H - k) / 2, k, k))

        f1, f2 = self._switch_fonts()
        lx = self._SW_W + self._SW_GAP
        tw = max(0, self.width() - lx)
        if en:
            c1 = QColor(_light_tint("#18181b") if lt else _tint("#f4f4f5"))
            c2 = QColor(_light_tint("#71717a") if lt else _tint("#a1a1aa"))
        else:
            # Same as the box checkbox / __T_TEXT_DISABLED__.
            c1 = QColor((LIGHT_TOKENS if lt else DARK_TOKENS)["__T_TEXT_DISABLED__"])
            c2 = c1
        p.setFont(f1)
        p.setPen(c1)
        m1 = QFontMetrics(f1)
        p.drawText(QRectF(lx, 1, tw, 20),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   m1.elidedText(self._label, Qt.TextElideMode.ElideRight, int(tw)))
        if self._desc:
            m2 = QFontMetrics(f2)
            p.setFont(f2)
            p.setPen(c2)
            # Ends exactly at _switch_content_h. One pixel lower cut the
            # bottoms off g, p and y.
            p.drawText(QRectF(lx, 21, tw, m2.height()),
                       Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
                       m2.elidedText(self._desc, self._desc_elide, int(tw)))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        app = QApplication.instance()
        accent = (app.property("nagoAccent") or "#6366f1") if app else "#6366f1"
        accent2 = (app.property("nagoAccent2") or "#818cf8") if app else "#818cf8"
        if self._danger:
            accent, accent2 = "#ef4444", "#f87171"
        if self._switch:
            self._paint_switch(p, accent, accent2)
            p.end()
            return

        h = self.height()
        box_y = (h - self._box) // 2
        box_rect = QRectF(1, box_y, self._box - 2, self._box - 2)

        # Background & border
        if not self.isEnabled():
            _theme = _current_theme()
            bg     = QColor(_t(DARK_TOKENS["__T_INPUT_DIS_BG__"], LIGHT_TOKENS["__T_INPUT_DIS_BG__"]))
            border = QColor(_tint("#2a2a2f")) if _theme == "dark" else QColor(_light_tint("#d2d2d9"))
        elif self._checked:
            bg     = QColor(accent2) if self._hovered else QColor(accent)
            border = bg
        elif self._hovered:
            _theme = _current_theme()
            bg     = QColor(_light_tint("#e8e8ec")) if _theme == "light" else QColor(_tint("#3d3d42"))
            border = QColor(accent2)
        else:
            _theme = _current_theme()
            bg     = QColor(_light_tint("#ffffff")) if _theme == "light" else QColor(_tint("#2d2d32"))
            border = QColor(_light_tint("#c4c4cf")) if _theme == "light" else QColor(_tint("#505058"))

        p.setPen(QPen(border, 1.5))
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(box_rect, 3, 3)

        # Checkmark
        if self._checked:
            if not self.isEnabled():
                # Faded, theme-aware — visible enough to read the checked
                # state, dim enough to look inert (was a too-bright #71717a).
                ck_color = (QColor(_light_tint("#b0b0ba")) if _current_theme() == "light"
                            else QColor(_tint("#4a4a52")))
            else:
                ck_color = QColor(_on_accent(accent))
            pen = QPen(ck_color, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            # Scale checkmark points to box size
            s = self._box - 2
            ox, oy = 1, box_y
            p.drawLine(
                QPoint(int(ox + s * 0.18), int(oy + s * 0.52)),
                QPoint(int(ox + s * 0.40), int(oy + s * 0.76))
            )
            p.drawLine(
                QPoint(int(ox + s * 0.40), int(oy + s * 0.76)),
                QPoint(int(ox + s * 0.82), int(oy + s * 0.24))
            )

        # Label
        if self._label:
            lx = self._box + self._spacing
            _theme = _current_theme()
            if not self.isEnabled():
                # Fades identically to every stylesheet-disabled control.
                color = QColor((LIGHT_TOKENS if _theme == "light" else DARK_TOKENS)["__T_TEXT_DISABLED__"])
            else:
                color = QColor(_light_tint("#18181b")) if _theme == "light" else QColor(_tint("#e4e4e7"))
            p.setPen(color)
            p.setFont(self.font())
            p.drawText(lx, 0, self.width() - lx, h,
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       self._label)

        p.end()


# ── Draggable Category Button ──────────────────────────────────────────────────
class _HairLine(QFrame):
    """A separator line exactly one screen pixel thick at any display scale.
    A 1 px line at 125 % is 1.25 screen pixels, which Qt rounds to 1 or 2
    depending on where it lands, so identical rules came out at different
    weights. Layout is untouched (same size, objectName and QSS margins as
    the QFrame it replaces, Qt still scales everything); only the drawing
    snaps: a cosmetic pen, antialiasing off. The colour is whatever the QSS
    or inline stylesheet gave as its background (Qt puts it in the
    palette's Window role)."""
    _INSET = {"sideSeparator": 8}       # its QSS margin sideways

    def event(self, e):
        r = super().event(e)
        if e.type() in (QEvent.Type.Polish, QEvent.Type.StyleChange):
            # The stylesheet sets this on polish and would then paint its
            # 1.25 px background under our line; the colour stays readable
            # from the palette.
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        return r

    def paintEvent(self, _e):
        col = self.palette().color(QPalette.ColorRole.Window)
        if col.alpha() == 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        pen = QPen(col)
        pen.setCosmetic(True)
        pen.setWidth(0)                 # cosmetic 0 = exactly one device pixel
        p.setPen(pen)
        # Through the exact middle (floats): an integer 0 can map to the
        # screen row just above the widget's own pixels and get clipped.
        r = QRectF(self.rect())
        if r.width() >= r.height():
            ins = self._INSET.get(self.objectName(), 0)
            y = r.center().y()
            p.drawLine(QPointF(r.left() + ins, y), QPointF(r.right() - ins, y))
        else:
            x = r.center().x()
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
        p.end()


class _ElideLabel(QLabel):
    """A label that ends in … when it doesn't fit, shows the full text on
    hover then, and never forces its column wider."""

    def __init__(self, text: str = "", parent=None, tooltip: bool = True):
        super().__init__(text, parent)
        self._full = text
        self._tip = tooltip
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)

    def setText(self, text: str):
        self._full = text or ""
        super().setText(self._full)
        self._elide()

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        fm = self.fontMetrics()
        shown = fm.elidedText(self._full, Qt.TextElideMode.ElideRight, max(0, self.width()))
        if shown != super().text():
            super().setText(shown)
        if self._tip:
            self.setToolTip(self._full if shown != self._full else "")


class _WholeLines(QObject):
    """Keeps a QTextEdit showing only whole lines: its height is exactly
    `lines` lines of its real font (measured after it's shown and styled, not
    guessed up front), and scrolling — wheel, scrollbar, selection — always
    comes to rest on a line boundary, so no half-cut line ever peeks in at
    the top or bottom. Use fit_whole_lines(edit, n)."""
    _WHEEL_PER_LINE = 40        # a mouse notch (120) = 3 lines

    def __init__(self, edit, lines: int):
        super().__init__(edit)
        self._e, self._n = edit, max(1, int(lines))
        self._acc = 0
        self._busy = False
        edit.document().setDocumentMargin(0)   # line k starts at k * line height
        edit.setSizePolicy(edit.sizePolicy().horizontalPolicy(), QSizePolicy.Policy.Fixed)
        edit.installEventFilter(self)
        edit.viewport().installEventFilter(self)
        sb = edit.verticalScrollBar()
        sb.valueChanged.connect(lambda _v: self._snap())
        sb.sliderReleased.connect(self._snap)
        QTimer.singleShot(0, self._fit)

    def line_h(self) -> float:
        doc = self._e.document().clone(self)
        doc.setDocumentMargin(0)
        doc.setTextWidth(1000)
        doc.setPlainText("M")
        h1 = doc.size().height()
        doc.setPlainText("M\nM")
        h2 = doc.size().height()
        doc.deleteLater()
        return max(1.0, h2 - h1 if h2 > h1 else h1)

    def _fit(self):
        e = self._e
        if self._busy:
            return
        self._busy = True
        try:
            e.ensurePolished()
            chrome = e.height() - e.viewport().height()
            if chrome < 0 or e.viewport().height() <= 0:
                chrome = 2 * e.frameWidth()
            want = chrome + round(self._n * self.line_h())
            if e.height() != want or e.minimumHeight() != want:
                e.setFixedHeight(want)
        finally:
            self._busy = False
        QTimer.singleShot(0, self._snap)

    def _snap(self):
        sb = self._e.verticalScrollBar()
        if sb.isSliderDown() or QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            return
        lh = self.line_h()
        v = sb.value()
        r = min(sb.maximum(), round(round(v / lh) * lh))
        if r != v:
            sb.setValue(r)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if obj is self._e:
            if t in (QEvent.Type.Show, QEvent.Type.FontChange, QEvent.Type.StyleChange,
                     QEvent.Type.Resize):
                QTimer.singleShot(0, self._fit)
        elif t == QEvent.Type.Wheel:
            sb = self._e.verticalScrollBar()
            if sb.maximum() <= 0:
                return False
            self._acc += ev.angleDelta().y()
            n = int(self._acc / self._WHEEL_PER_LINE)
            if n:
                self._acc -= n * self._WHEEL_PER_LINE
                lh = self.line_h()
                k = round(sb.value() / lh) - n
                sb.setValue(max(0, min(sb.maximum(), round(k * lh))))
            ev.accept()
            return True
        elif t == QEvent.Type.MouseButtonRelease:
            QTimer.singleShot(0, self._snap)
        return False


def fit_whole_lines(edit, lines: int) -> "_WholeLines":
    """Size a QTextEdit to exactly `lines` lines and keep it scrolled to whole lines."""
    old = getattr(edit, "_whole_lines", None)
    if old is not None:
        old._n = max(1, int(lines))
        QTimer.singleShot(0, old._fit)
        return old
    edit._whole_lines = _WholeLines(edit, lines)
    return edit._whole_lines


class FixedSlotLabel(QLabel):
    """A word-wrapped label that takes the height its layout gives it and
    never asks for its own. A wrapping QLabel reports height-for-width, and
    inside a stacked widget that switches the whole page's scroll area to
    height-for-width sizing, which grows the page to its preferred height:
    a scrollbar flashes in, and the stretch item jumps, while it shows."""
    def hasHeightForWidth(self) -> bool:
        return False


class LeftDoubleClickList(QListWidget):
    """QListWidget whose double-click acts only for the left button. Qt emits
    itemDoubleClicked for any button, so a right double-click used to
    act like a left one (restored a backup, picked an exe)."""
    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseDoubleClickEvent(event)
