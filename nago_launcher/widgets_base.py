"""Base UI pieces: NAGO dialog base and message box, Qt style, tooltips, smooth scrolling, checkbox, small labels."""

import os

from PyQt6.QtCore import (
    pyqtSignal, QEasingCurve, QEvent, QObject, QPoint, QPointF, QPropertyAnimation,
    QRect, QRectF, QSize, Qt, QTimer,
)
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPalette, QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QMessageBox, QProxyStyle,
    QPushButton, QScrollArea, QSizePolicy, QSlider, QStyle, QTabBar, QVBoxLayout,
    QWidget,
)

from .assets import PH
from .theme import _current_theme, _t, _tint, DARK_TOKENS, LIGHT_TOKENS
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


class _NAGODialog(QDialog):
    """Base class for all NAGO dialogs — adds a painted drop shadow and dragging."""
    _SHADOW = 12
    _SCRIM_ALPHA = 128            # ~50% black behind the dialog; tune here

    def __init__(self, parent=None):
        super().__init__(parent)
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
                 buttons=("OK",), default_button="OK", checkbox_label: str = ""):
        """checkbox_label: when non-empty, renders a NAGOCheckBox above the
        button row and exposes its state via checkbox_checked(). Added for
        "Don't ask again" on the NW.js runtime-unavailable prompt; opt-in and
        default off, so every existing call site is unaffected."""
        super().__init__(parent)
        self._result = default_button
        self._checkbox = None
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumWidth(360 + self._SHADOW * 2)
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

        # ── Buttons ────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()
        for label in buttons:
            btn = QPushButton(label)
            if label == default_button:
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

    _check_px: "QPixmap | None" = None  # cached at class level

    @classmethod
    def _checkmark(cls) -> "QPixmap":
        """Return the cached checkmark pixmap, rendering it on first call."""
        if cls._check_px is not None:
            return cls._check_px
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
        p.setPen(QColor("#ffffff"))
        p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, chr(PH["check"]))
        p.end()
        cls._check_px = px.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation
        )
        return cls._check_px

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
                border = QColor("#d2d2d9") if _theme == "light" else QColor(_tint("#3d3d42"))
            elif checked or indeterminate:
                app    = QApplication.instance()
                accent = (app.property("nagoAccent") or "#6366f1") if app else "#6366f1"
                bg     = QColor(accent).lighter(115) if hovered else QColor(accent)
                border = bg
            elif hovered:
                _theme  = _current_theme()
                app     = QApplication.instance()
                accent2 = (app.property("nagoAccent2") or "#818cf8") if app else "#818cf8"
                bg      = QColor("#e8e8ec") if _theme == "light" else QColor(_tint("#3d3d42"))
                border  = QColor(accent2)
            else:
                _theme = _current_theme()
                bg     = QColor("#ffffff") if _theme == "light" else QColor(_tint("#2d2d32"))
                border = QColor("#c4c4cf") if _theme == "light" else QColor(_tint("#505058"))

            painter.setPen(QPen(border, 1.5))
            painter.setBrush(QBrush(bg))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 5, 5)

            # ── Checkmark glyph ───────────────────────────────────────────
            if checked or indeterminate:
                px = self._checkmark()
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


class NAGOToolTip(QWidget):
    """Custom rounded tooltip popup (frameless + translucent).

    Native QToolTip windows are opaque top-levels — QSS border-radius on
    them paints square corner artifacts, so rounded tooltips require a
    custom widget, same recipe as the context menus. On Wayland the popup
    is re-parented to the hovered widget's top-level window on every show
    so Qt anchors it as a proper xdg_popup instead of guessing a transient
    parent (verified on KDE Wayland via standalone test, 11-07-2026).

    Colors are read live from DARK_TOKENS/LIGHT_TOKENS at show/paint time,
    so theme switches need no extra wiring.
    """

    _MAX_W = 450  # popup max width; label wraps inside (420 at 14 px, scaled with the font)
    # THE tooltip text size — every tooltip in the app is this widget. History:
    # 14 → 16 (May) → 14 → 15 (Nov).
    _FONT_PX = 15
    _H_PAD = 13   # horizontal layout margin; content budget = _MAX_W - 2*_H_PAD

    def __init__(self):
        super().__init__(None, Qt.WindowType.ToolTip
                         | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._lbl = QLabel(self)
        self._lbl.setWordWrap(True)
        # Font set explicitly (NOT via stylesheet) so fontMetrics is reliable
        # at measure time. Stylesheet fonts aren't applied until polish, so a
        # width computed from stylesheet-font metrics in show_for would read
        # the wrong (default) font and mis-wrap.
        _f = QFont()
        _f.setFamilies(["Inter", "Noto Sans", "sans-serif"])
        _f.setPixelSize(self._FONT_PX)
        self._lbl.setFont(_f)
        _lay = QVBoxLayout(self)
        _lay.setContentsMargins(self._H_PAD, 9, self._H_PAD, 9)
        _lay.addWidget(self._lbl)

    def _tokens(self) -> dict:
        return LIGHT_TOKENS if _current_theme() == "light" else DARK_TOKENS

    def paintEvent(self, ev):
        _tk = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(_tk["__T_BORDER__"]), 1))
        p.setBrush(QBrush(QColor(_tk["__T_TOOLTIP_BG__"])))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 8, 8)

    def show_for(self, widget: QWidget, text: str, global_pos: QPoint):
        # Re-parent to the hovered widget's top-level window so Wayland
        # gets a real popup anchor. setParent() resets window flags and
        # attributes — re-apply them.
        _win = widget.window()
        if self.parent() is not _win:
            self.setParent(_win, Qt.WindowType.ToolTip
                           | Qt.WindowType.FramelessWindowHint)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        _tk = self._tokens()
        # Font lives on the label (set in __init__); only color/background
        # vary by theme, so the stylesheet carries just those.
        # font-size MUST be here too. The app-wide `QWidget { font-size: 14px }`
        # rule in the QSS beats setFont() as soon as this stylesheet polishes
        # the label, so the size set in __init__ was silently ignored and
        # every change to it did nothing. The widget's own stylesheet wins
        # over the app's.
        self._lbl.setStyleSheet(
            f"color: {_tk['__T_TEXT__']}; background: transparent; "
            f"font-size: {self._FONT_PX}px;")
        # Author-placed single '\n' breaks were sized for a wider popup and
        # orphan words in this box — flatten them to spaces and let the label
        # choose its own breaks. Blank-line breaks ('\n\n') stay as intentional
        # hard breaks; runs of spaces (e.g. aligned env-var lists) are kept.
        _txt = "\n\n".join(_p.replace("\n", " ") for _p in text.split("\n\n"))
        self._lbl.setText(_txt)
        # A previous show pinned the label via setFixedWidth (min==max). Clear
        # that first, or minimumSizeHint/heightForWidth read the stale width
        # and every later tip inherits the last one's size (single-word tips
        # were coming out full-width because of this).
        self._lbl.setMinimumWidth(0)
        self._lbl.setMaximumWidth(16777215)  # QWIDGETSIZE_MAX
        # Size the box to the tightest width that still fits in the MINIMUM
        # number of lines, using QLabel's OWN layout engine (heightForWidth)
        # as the single source of truth — no separate metrics pass to disagree
        # with the render, so no off-by-a-few-pixels orphaning. Floor at the
        # widest unbreakable word (minimumSizeHint) so single-word tips don't
        # collapse toward 1px. Result: balanced, gap-free wrapping.
        _budget = self._MAX_W - 2 * self._H_PAD
        _h_full = self._lbl.heightForWidth(_budget)
        _lo = max(1, self._lbl.minimumSizeHint().width())
        _hi = _budget
        _best = _budget
        while _lo <= _hi:
            _mid = (_lo + _hi) // 2
            if self._lbl.heightForWidth(_mid) <= _h_full:
                _best = _mid
                _hi = _mid - 1
            else:
                _lo = _mid + 1
        self._lbl.setFixedWidth(_best)
        self.adjustSize()
        # Native-style offset: below-right of the cursor, clamped on-screen.
        _pos = global_pos + QPoint(2, 18)
        _scr = (widget.screen() or QApplication.primaryScreen()).availableGeometry()
        if _pos.x() + self.width() > _scr.right():
            _pos.setX(_scr.right() - self.width())
        if _pos.y() + self.height() > _scr.bottom():
            _pos.setY(global_pos.y() - self.height() - 2)
        self.move(_pos)
        self.show()


class NAGOToolTipFilter(QObject):
    """App-wide event filter that replaces native QToolTip with NAGOToolTip.

    Shows the custom popup IMMEDIATELY on QEvent.ToolTip. No timer here:
    Qt's internal tooltip scheduler already delays event delivery by
    SH_ToolTip_WakeUpDelay (400ms, set in NAGOStyle) and handles the
    warm/asleep instant-reshow window (SH_ToolTip_FallAsleepDelay, 2s
    default). A previous build stacked its own 250ms timer + 1.5s warm
    window on top of Qt's — mismatched schedulers made delays swing
    between ~0/250/650ms. Never re-add a delay in this filter.

    Empty-text ToolTip events return False so Qt's child→parent help-event
    propagation keeps working: NAGO sets tooltips on container widgets
    (e.g. stat rows) whose children have none — returning True there would
    swallow the event before it reaches the tooltip-bearing ancestor.

    Once visible, further ToolTip events for the same widget are ignored
    (native tooltips stay planted; repositioning per-event made the tip
    chase the cursor). Hides on: owner Leave/Hide, and any mouse press /
    wheel / key press / window deactivate app-wide.

    Per-part tooltips: item-view rows, header sections and tabs keep their
    text on the item, not the widget (toolTip() is empty), and Qt shows
    them with the DE's QToolTip. _part_tip reads that text here so they get
    this popup too; the tip then hides as the cursor leaves that part.
    """

    def __init__(self, app):
        super().__init__(app)
        # The tip is created lazily and may be recreated: show_for()
        # re-parents it to the hovered widget's top-level window (Wayland
        # popup anchoring), which transfers Qt OWNERSHIP. When that window
        # is destroyed (any dialog closing), Qt deletes the tip with it —
        # the Python wrapper then points at a dead C++ object. All access
        # goes through _tip_widget(), which detects deletion and rebuilds.
        self._tip = None
        self._owner = None     # widget the visible tip belongs to
        self._text = ""        # what it shows
        self._part = None      # owner-local QRect of a per-part tip, else None

    def _tip_widget(self):
        from PyQt6 import sip as _sip
        if self._tip is None or _sip.isdeleted(self._tip):
            self._tip = NAGOToolTip()
        return self._tip

    @staticmethod
    def _part_tip(obj, pos):
        """(text, rect) for widgets Qt gives per-part tooltips — the row,
        section or tab under `pos` — or None for any other widget."""
        try:
            _p = obj.parent()
            if isinstance(_p, QHeaderView) and obj is _p.viewport():
                _s, _m = _p.logicalIndexAt(pos), _p.model()
                if _s < 0 or _m is None:
                    return "", None
                _v = _m.headerData(_s, _p.orientation(), Qt.ItemDataRole.ToolTipRole)
                _a, _l = _p.sectionViewportPosition(_s), _p.sectionSize(_s)
                _r = (QRect(_a, 0, _l, obj.height())
                      if _p.orientation() == Qt.Orientation.Horizontal
                      else QRect(0, _a, obj.width(), _l))
                return (str(_v) if _v else ""), _r
            if isinstance(_p, QAbstractItemView) and obj is _p.viewport():
                _i = _p.indexAt(pos)
                if not _i.isValid():
                    return "", None
                _v = _i.data(Qt.ItemDataRole.ToolTipRole)
                return (str(_v) if _v else ""), _p.visualRect(_i)
            if isinstance(obj, QTabBar):
                _i = obj.tabAt(pos)
                return (obj.tabToolTip(_i), obj.tabRect(_i)) if _i >= 0 else ("", None)
        except RuntimeError:
            pass
        return None

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.Type.ToolTip and isinstance(obj, QWidget):
            part = self._part_tip(obj, ev.pos())
            text, rect = part if part is not None else (obj.toolTip(), None)
            if not text:
                if self._owner is obj:
                    self._hide()  # moved onto a row/tab without a tip
                return False  # let Qt propagate to a tooltip-bearing parent
            tip = self._tip_widget()
            if self._owner is obj and self._text == text and tip.isVisible():
                return True   # already showing this tip — stay put
            tip.show_for(obj, text, ev.globalPos())
            self._owner, self._text, self._part = obj, text, rect
            return True       # suppress the native tooltip
        if (t == QEvent.Type.MouseMove and self._part is not None
                and obj is self._owner
                and not self._part.contains(ev.position().toPoint())):
            self._hide()      # left the row/section/tab the tip is about
            return False
        if t in (QEvent.Type.MouseButtonPress,
                 QEvent.Type.Wheel,
                 QEvent.Type.KeyPress,
                 QEvent.Type.WindowDeactivate):
            self._hide()
        elif t in (QEvent.Type.Leave, QEvent.Type.Hide):
            if obj is self._owner:
                self._hide()
        return False

    def _hide(self):
        self._owner, self._text, self._part = None, "", None
        tip = self._tip
        if tip is None:
            return
        from PyQt6 import sip as _sip
        if _sip.isdeleted(tip):
            self._tip = None   # host window destroyed the tip with itself
            return
        if tip.isVisible():
            tip.hide()
        # Detach from the host window while idle. show_for() re-parents the
        # tip into the hovered widget's top-level (Wayland popup anchoring),
        # which transfers Qt OWNERSHIP — leaving it parented means any dialog
        # closing deletes the tip's C++ side, and the stale-wrapper churn
        # that follows corrupts SIP's registry walk during QApplication
        # release (SEGV at `del app`, field crash 11-07-2026). Re-parenting
        # to None on every hide shrinks the ownership window to only while
        # the tip is visible. setParent() resets flags/attributes — re-apply
        # (show_for() does the same on its side).
        if tip.parent() is not None:
            tip.setParent(None, Qt.WindowType.ToolTip
                          | Qt.WindowType.FramelessWindowHint)
            tip.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            tip.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)


class NAGOSmoothScroller(QObject):
    """Smooth mouse-wheel scrolling for a QScrollArea.

    Event filter on the scroll area's viewport. Intercepts wheel events
    that carry only angleDelta (physical mouse wheels) and glides the
    vertical scrollbar to the target with a short OutSine animation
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

    Consecutive ticks retarget the running animation from the current
    position (endValue-based accumulation), so fast flicks merge into
    one longer glide instead of queueing.

    `on_glide_changed(bool)` fires True when a glide starts and False
    when it finishes or is cancelled — the grid uses it to suppress
    card hover churn while content sweeps under the cursor.
    """

    _DURATION_MS = 130   # glide settle time; 150→110→85→95→130, tuned on hardware (08-11 via NAGO_GLIDE_MS)

    def __init__(self, scroll_area, blocked=None, on_glide_changed=None):
        super().__init__(scroll_area)
        self._sa = scroll_area
        self._blocked = blocked or (lambda: False)
        self._on_glide = on_glide_changed or (lambda on: None)
        self._acc = 0.0          # sub-step remainder for hi-res wheels
        self._gliding = False
        # Settings → Advanced → Behavior → "Smooth scrolling". Checked at
        # every wheel event so the Save-Settings apply path can flip it
        # without rebuilding anything. When False, wheels take Qt's native
        # instant path.
        self.enabled = True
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
        # OutSine — gentlest of the Out curves. History: OutCubic felt
        # heavy at 110ms; OutQuad (tried 18-07) felt worse; OutCubic@85
        # felt twitchy. OutSine@95 = soft settle without the Cubic tail; 130 picked 08-11 on hardware (95 was too short to notice).
        self._anim.setEasingCurve(QEasingCurve.Type.OutSine)
        self._anim.finished.connect(self._on_finished)
        scroll_area.viewport().installEventFilter(self)

    def eventFilter(self, obj, ev):
        if ev.type() != QEvent.Type.Wheel:
            return False
        if not self.enabled:
            return False          # feature off — native instant scroll
        if not ev.pixelDelta().isNull():
            return False          # touchpad — native pixel-smooth path
        dy = ev.angleDelta().y()
        if dy == 0:
            return False          # horizontal wheel — not ours
        if self._blocked():
            self.cancel()
            return False          # drag active — native instant scroll
        bar = self._sa.verticalScrollBar()
        step = QApplication.wheelScrollLines() * max(1, bar.singleStep())
        self._acc += -dy * step / 120.0
        move = int(self._acc)
        self._acc -= move
        base = (self._anim.endValue()
                if self._anim.state() == QPropertyAnimation.State.Running
                else bar.value())
        target = max(bar.minimum(), min(bar.maximum(), base + move))
        if target == bar.value():
            return True
        self._anim.stop()
        self._anim.setStartValue(bar.value())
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

    def _switch_fonts(self):
        f1 = QFont(self.font())
        f1.setPixelSize(14)
        f1.setWeight(QFont.Weight.Medium)
        f2 = QFont(self.font())
        f2.setPixelSize(12)
        return f1, f2

    def sizeHint(self):
        if getattr(self, "_switch", False):
            f1, f2 = self._switch_fonts()
            m1, m2 = QFontMetrics(f1), QFontMetrics(f2)
            tw = m1.horizontalAdvance(self._label)
            th = 20
            if self._desc:
                tw = max(tw, m2.horizontalAdvance(self._desc))
                th += 1 + m2.height()
            return QSize(self._SW_W + self._SW_GAP + tw + 4, max(self._SW_H + 2, th))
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
        tr = QRectF(0.5, 1.5, self._SW_W - 1, self._SW_H - 1)
        if on:
            track = QColor(accent2 if (self._hovered and en) else accent)
        else:
            track = QColor("#d4d4da" if lt else _tint("#3a3a40"))
            if self._hovered and en:
                track = QColor("#c6c6ce" if lt else _tint("#45454c"))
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
            c1 = QColor("#18181b" if lt else _tint("#f4f4f5"))
            c2 = QColor("#71717a" if lt else _tint("#a1a1aa"))
        else:
            # Same as the box checkbox / __T_TEXT_DISABLED__.
            c1 = QColor("#c6c6ce" if lt else _tint("#3d3d44"))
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
            p.drawText(QRectF(lx, 22, tw, m2.height()),
                       Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
                       m2.elidedText(self._desc, Qt.TextElideMode.ElideRight, int(tw)))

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
            border = QColor(_tint("#2a2a2f")) if _theme == "dark" else QColor("#d2d2d9")
        elif self._checked:
            bg     = QColor(accent2) if self._hovered else QColor(accent)
            border = bg
        elif self._hovered:
            _theme = _current_theme()
            bg     = QColor("#e8e8ec") if _theme == "light" else QColor(_tint("#3d3d42"))
            border = QColor(accent2)
        else:
            _theme = _current_theme()
            bg     = QColor("#ffffff") if _theme == "light" else QColor(_tint("#2d2d32"))
            border = QColor("#c4c4cf") if _theme == "light" else QColor(_tint("#505058"))

        p.setPen(QPen(border, 1.5))
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(box_rect, 3, 3)

        # Checkmark
        if self._checked:
            if not self.isEnabled():
                # Faded, theme-aware — visible enough to read the checked
                # state, dim enough to look inert (was a too-bright #71717a).
                ck_color = (QColor("#b0b0ba") if _current_theme() == "light"
                            else QColor(_tint("#4a4a52")))
            else:
                ck_color = QColor("#ffffff")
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
                # Matches __T_TEXT_DISABLED__ (kept in sync manually — this
                # painter can't read QSS tokens) so custom checkboxes fade
                # identically to every stylesheet-disabled control.
                color = QColor("#c6c6ce") if _theme == "light" else QColor(_tint("#3d3d44"))
            else:
                color = QColor("#18181b") if _theme == "light" else QColor(_tint("#e4e4e7"))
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


class LeftDoubleClickList(QListWidget):
    """QListWidget whose double-click acts only for the left button. Qt emits
    itemDoubleClicked for any button, so a right double-click used to
    act like a left one (restored a backup, picked an exe)."""
    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseDoubleClickEvent(event)
