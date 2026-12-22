"""Shared widgets: category pill strip, segmented tabs, choice bar, hero banner."""

import collections
import hashlib
import os
import threading
from pathlib import Path

from PyQt6.QtCore import (
    pyqtSignal, QEasingCurve, QEvent, QRectF, QSize, Qt, QTimer, QVariantAnimation,
)
from PyQt6.QtGui import (
    QColor, QFont, QFontMetrics, QIcon, QImage, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, qGray,
)
from PyQt6.QtWidgets import (
    QApplication, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QLayout, QScrollArea,
    QPushButton, QSizePolicy, QSlider, QStyle, QStyledItemDelegate, QStyleOptionButton, QStylePainter, QVBoxLayout,
    QWidget,
)

from .widgets_base import _HairLine
from .common import THUMB_CACHE
from .theme import FIELD_HEIGHT, _current_theme, _hex_to_rgba, _light_tint, _t, _tint, DARK_TOKENS, LIGHT_TOKENS
from .icons import ph_icon


class CategoryPillStrip(QWidget):
    """A row of category pills that share a fixed width.

    When the pills fit, they sit at their natural width, left-aligned. When
    they don't, they shrink fairly (max-min share: short names keep their full
    width, long ones split what's left) and their text ends in "…" rather
    than being cut mid-letter.

    Hovering a shrunk pill animates it open to its full width, taking the
    room from the others. Two things stop the row from chasing the cursor:
      • ANIM_MS — the change is eased, not snapped, so a pill that moves
        under the pointer moves smoothly rather than jumping onto it;
      • COLLAPSE_DELAY_MS — leaving a pill doesn't shrink it straight away,
        so sliding across the gap to the next pill switches the expansion
        directly instead of collapsing everything and re-expanding.
    While a pill is open, the others may drop below their resting minimum
    to HOVER_MIN — blank colour chips — otherwise a crowded row (7 pills
    plus two runner badges) leaves the hovered pill only ~50px to grow into,
    which defeats the point. A name longer than the whole row expands as far
    as that allows, stays elided, and carries its full text as a tooltip.

    Pills are placed with setGeometry, not a layout: a layout would fight the
    animated widths and re-apply minimum size hints (a QLabel's minimum is its
    full text, which is exactly what caused the hard clipping this replaces).
    Styling comes from QLabel#catBadge in the QSS; padding is honoured because
    eliding measures contentsRect(), which QSS padding shrinks."""

    SPACING = 6
    MIN_PILL = 30            # at rest: padding + "…" — nothing narrower
    HOVER_MIN = 14           # while another pill is open: a blank colour chip
    ANIM_MS = 120
    COLLAPSE_DELAY_MS = 150
    HEIGHT = 24

    def __init__(self, names, parent=None):
        super().__init__(parent)
        self.setObjectName("transparentBg")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.HEIGHT)
        self._full = list(names)
        self._pills = []
        for _n in self._full:
            _p = QLabel(_n, self)
            _p.setObjectName("catBadge")
            _p.setAlignment(Qt.AlignmentFlag.AlignCenter)
            _p.installEventFilter(self)
            self._pills.append(_p)
        self._natural = None      # measured lazily, once the QSS is polished in
        self._hover = None
        self._cur = []
        self._from = []
        self._to = []
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(self.ANIM_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)
        self._collapse = QTimer(self)
        self._collapse.setSingleShot(True)
        self._collapse.setInterval(self.COLLAPSE_DELAY_MS)
        self._collapse.timeout.connect(lambda: self._set_hover(None))

    # ── measurement ──────────────────────────────────────────────────────
    def _naturals(self) -> list:
        if self._natural is None:
            out = []
            for _p, _n in zip(self._pills, self._full):
                _p.ensurePolished()
                _p.setText(_n)
                out.append(_p.sizeHint().width())
            self._natural = out
        return self._natural

    def sizeHint(self) -> QSize:
        nat = self._naturals()
        return QSize(sum(nat) + self.SPACING * max(0, len(nat) - 1), self.HEIGHT)

    def minimumSizeHint(self) -> QSize:
        nat = self._naturals()
        mins = sum(min(self.MIN_PILL, w) for w in nat)
        return QSize(mins + self.SPACING * max(0, len(nat) - 1), self.HEIGHT)

    # ── width planning ───────────────────────────────────────────────────
    @staticmethod
    def _fair_share(nat, avail, mins) -> list:
        """Max-min fair split: pills narrower than the running share keep
        their natural width; the rest divide what remains equally, never
        below their minimum."""
        out = [0.0] * len(nat)
        left = float(avail)
        todo = sorted(range(len(nat)), key=lambda i: nat[i])
        while todo:
            share = left / len(todo)
            i = todo[0]
            if nat[i] <= share:
                out[i] = float(nat[i])
                left -= nat[i]
                todo.pop(0)
            else:
                for j in todo:
                    out[j] = max(float(mins[j]), share)
                break
        return out

    def _targets(self, hover) -> list:
        nat = self._naturals()
        n = len(nat)
        if not n:
            return []
        avail = max(0, self.width() - self.SPACING * (n - 1))
        if sum(nat) <= avail:
            return [float(w) for w in nat]
        mins = [min(self.MIN_PILL, w) for w in nat]
        if hover is None:
            return self._fair_share(nat, avail, mins)
        mins = [min(self.HOVER_MIN, w) for w in nat]
        others = [i for i in range(n) if i != hover]
        h = max(float(mins[hover]),
                min(float(nat[hover]), avail - sum(mins[i] for i in others)))
        rest = self._fair_share([nat[i] for i in others], avail - h,
                                [mins[i] for i in others])
        out = [0.0] * n
        out[hover] = h
        for i, w in zip(others, rest):
            out[i] = w
        return out

    # ── placement ────────────────────────────────────────────────────────
    def _apply(self, widths):
        self._cur = list(widths)
        x = 0.0
        for _p, _full, w in zip(self._pills, self._full, widths):
            x0, x1 = round(x), round(x + w)
            _p.setGeometry(x0, 0, max(0, x1 - x0), self.HEIGHT)
            _room = _p.contentsRect().width()
            _fm = _p.fontMetrics()
            if _fm.horizontalAdvance(_full) <= _room + 1:
                _txt = _full
            else:
                _txt = _fm.elidedText(_full, Qt.TextElideMode.ElideRight, max(0, _room))
            if _p.text() != _txt:
                _p.setText(_txt)
            _tip = _full if _txt != _full else ""
            if _p.toolTip() != _tip:
                _p.setToolTip(_tip)
            x += w + self.SPACING

    def _animate_to(self, target):
        self._anim.stop()
        if not self._cur or len(self._cur) != len(target):
            self._apply(target)
            return
        if all(abs(a - b) < 0.5 for a, b in zip(self._cur, target)):
            self._apply(target)
            return
        self._from = list(self._cur)
        self._to = list(target)
        self._anim.start()

    def _on_anim(self, v):
        v = float(v)
        self._apply([a + (b - a) * v for a, b in zip(self._from, self._to)])

    def _set_hover(self, idx):
        if idx == self._hover:
            return
        self._hover = idx
        self._animate_to(self._targets(idx))

    # ── events ───────────────────────────────────────────────────────────
    def eventFilter(self, obj, ev):
        if obj in self._pills:
            _t = ev.type()
            if _t == QEvent.Type.Enter:
                self._collapse.stop()
                self._set_hover(self._pills.index(obj))
            elif _t == QEvent.Type.Leave:
                self._collapse.start()
        return super().eventFilter(obj, ev)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._anim.stop()
        self._apply(self._targets(self._hover))

    def showEvent(self, ev):
        super().showEvent(ev)
        self._apply(self._targets(self._hover))


class _ImportListDelegate(QStyledItemDelegate):
    """Import list rows: game name, with a muted hint (appid / store / "In
    library") right-aligned. Greyed rows are the ones already imported."""
    def sizeHint(self, option, index):
        s = super().sizeHint(option, index)
        return QSize(s.width(), 34)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        hint = index.data(Qt.ItemDataRole.UserRole + 1)
        if hint and option.rect.width() > 0:
            font = QFont(option.font)
            font.setPixelSize(13)
            width = min(QFontMetrics(font).horizontalAdvance(hint), option.rect.width() * 2 // 5)
            option.text = option.fontMetrics.elidedText(
                option.text, Qt.TextElideMode.ElideRight, max(0, option.rect.width() - width - 40))

    def paint(self, p, option, index):
        super().paint(p, option, index)
        hint = index.data(Qt.ItemDataRole.UserRole + 1)
        if not hint:
            return
        p.save()
        f = QFont(option.font)
        f.setPixelSize(13)
        p.setFont(f)
        _sel = bool(option.state & QStyle.StateFlag.State_Selected)
        p.setPen(QColor(255, 255, 255, 190) if _sel else QColor(_t("#8b8b94", "#71717a")))
        r = option.rect.adjusted(0, 0, -12, 0)
        hint = p.fontMetrics().elidedText(str(hint), Qt.TextElideMode.ElideRight, option.rect.width() * 2 // 5)
        p.drawText(r, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, hint)
        p.restore()


def _section_accent():
    app = QApplication.instance()
    # Paper's second accent is already the readable one (_apply_stylesheet).
    plain = _current_theme() == "light" and app and app.property("nagoPalette") != "paper"
    key, fallback = (("nagoAccent", "#6366f1") if plain
                     else ("nagoAccent2", "#818cf8"))
    return (app.property(key) or fallback) if app else fallback


class _SegTab(QPushButton):
    """One segment of the Edit/Add dialogs' section bar (horizontal tabs).
    Same small API the old left nav had — setActive / setStatus — so every
    caller (visibility syncs, status refresh) stays unchanged. The status
    line has no room under a tab label, so it becomes the tab's tooltip."""

    def __init__(self, icon: str, label: str, parent=None):
        super().__init__(f"  {label}", parent)
        self._icon_name = icon
        self._active = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(34)
        self.setIconSize(QSize(18, 18))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self._repaint_icon()

    def _repaint_icon(self):
        lt = _current_theme() == "light"
        if not self.isEnabled():
            col = LIGHT_TOKENS["__T_TEXT_DISABLED__"] if lt else _tint("#3d3d44")
        elif self._active:
            col = _section_accent()
        else:
            col = _light_tint("#71717a") if lt else _tint("#7e7e88")
        self.setIcon(ph_icon(self._icon_name, 18, col))

    def setActive(self, active: bool):
        self._active = bool(active)
        self.setChecked(self._active)
        self._repaint_icon()

    def setStatus(self, text: str):
        if text != self.toolTip():
            self.setToolTip(text or "")

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.EnabledChange:
            self._repaint_icon()

    def nextCheckState(self):
        # Clicking never un-checks: the owner decides what is active.
        pass


def section_title(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setObjectName("sectionLabel")
    return label


def section_divider() -> QFrame:
    line = _HairLine()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setObjectName("dialogSepFlush")
    line.setFixedHeight(1)
    return line


def section_pane():
    pane = QFrame()
    pane.setObjectName("settingsSection")
    pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(0)
    return pane, layout


def section_page():
    page = QWidget()
    page.setObjectName("v2Page")
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)
    # A long label must not force the entire page wider than its viewport.
    # Preserve vertical size hints so short screens can still scroll.
    page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
    return page, layout


def section_scroll(page):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setObjectName("v2Scroll")
    # Style before attaching the page to avoid re-polishing every child.
    scroll.setStyleSheet(
        "QScrollArea#v2Scroll, QWidget#qt_scrollarea_viewport,"
        " QWidget#v2Page { background: transparent; border: none; }")
    scroll.setWidget(page)
    return scroll


def add_section(nav, stack, icon, label, page, on_select):
    item = _SegTab(icon, label)
    item.clicked.connect(on_select)
    nav.addWidget(item, 1)
    scroll = section_scroll(page)
    stack.addWidget(scroll)
    return item, scroll


def _v2_segbar() -> "tuple[QFrame, QHBoxLayout]":
    """The rounded bar the section tabs sit in (Edit + Add dialogs)."""
    bar = QFrame()
    bar.setObjectName("v2SegBar")
    _v2_segbar_restyle(bar)
    # No drop shadow: it spilled past the bar's own rect and whatever row
    # held it cut it off flat (Settings → Theme, the choice bars).
    h = QHBoxLayout(bar)
    h.setContentsMargins(4, 4, 4, 4)
    h.setSpacing(4)
    return bar, h


def _choice_foreground():
    # Keep bright accents such as yellow legible on a pale selected segment.
    color = QColor(_section_accent())
    if _current_theme() == "light" and qGray(color.rgb()) > 100:
        color = color.darker(qGray(color.rgb()))
    return color.name()


def _v2_segbar_restyle(bar: "QFrame"):
    accent = _section_accent()
    tint = _hex_to_rgba(accent, 0.18 if _current_theme() == "dark" else 0.12)
    bar.setStyleSheet(
        "QFrame#v2SegBar { background: qlineargradient(x1:0, y1:0, x2:0, y2:1,"
        f" stop:0 {_t('#26262b', '#ffffff')}, stop:1 {_t('#1f1f24', '#f4f4f7')});"
        f" border: 1px solid {_t('#45454e', '#cfcfd7')}; border-radius: 14px; }}"
        "QFrame#v2SegBar QPushButton { border: none; border-radius: 10px;"
        " background: transparent; padding: 0 8px; font-size: 13px; font-weight: 600;"
        f" color: {_t('#a1a1aa', '#52525b')}; }}"
        f"QFrame#v2SegBar QPushButton:hover {{ background: {_t('#2c2c32', '#ececf1')}; }}"
        f"QFrame#v2SegBar QPushButton:checked {{ background: {_t('#3a3a43', '#e1e1e7')};"
        f" color: {_section_accent()}; }}"
        f"QFrame#v2SegBar QPushButton#choice:checked {{ background: {tint}; color: {_choice_foreground()}; }}"
        f"QFrame#v2SegBar QPushButton#choice:checked:disabled {{ background: {_t('#303036', '#ececf1')};"
        f" color: {_t('#868690', '#83838d')}; }}"
        f"QFrame#v2SegBar QPushButton:disabled {{ color: {_t('#3d3d44', LIGHT_TOKENS['__T_TEXT_DISABLED__'])}; }}")


def _tight_btn(btn, h: int):
    """Fixed height for a button, with the stylesheet's vertical padding
    dropped (see _apply_stylesheet), so the text gets the whole height and
    descenders aren't cut."""
    btn.setFixedHeight(h)
    btn.setProperty("tight", True)
    btn.style().unpolish(btn)
    btn.style().polish(btn)


class _ChoiceButton(QPushButton):
    """Reserve room for the check even when only the centered label is drawn."""

    def __init__(self, text, icon=None):
        super().__init__(text)
        self.setObjectName("choice")
        self.setCheckable(True)
        self._source = icon if isinstance(icon, QIcon) else ph_icon(icon, 18) if icon else QIcon()
        self.restyle()

    def restyle(self):
        # Keep import-source icons alongside the checkmark.
        width = 18 if self._source.isNull() else 42
        pm = QPixmap(width * 2, 36)
        pm.setDevicePixelRatio(2)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(_choice_foreground()), 2.4, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        tick = QPainterPath()
        tick.moveTo(3, 9)
        tick.lineTo(7, 13)
        tick.lineTo(15, 4)
        painter.drawPath(tick)
        if not self._source.isNull():
            self._source.paint(painter, 24, 0, 18, 18)
        painter.end()
        self.setIconSize(QSize(width, 18))
        self.setIcon(QIcon(pm))

    def paintEvent(self, event):
        # Change only the paint option. Changing the actual icon on toggle
        # would resize the segments and move the click targets.
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        if not self.isChecked():
            opt.icon = self._source
            opt.iconSize = QSize(18, 18)
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, opt)


class NAGOChoiceBar(QWidget):
    """Pick one of a few options. NAGO's one style for a choice — the raised
    bar from Settings → Theme and the dialogs' section tabs: equal halves,
    the chosen one lifted with the accent text. `changed` fires only on a
    real change by the user; setCurrent() is silent."""
    changed = pyqtSignal(int)

    def __init__(self, options, current: int = 0, icons=None, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.bar, h = _v2_segbar()
        self.bar.setFixedHeight(FIELD_HEIGHT)
        h.setContentsMargins(3, 3, 3, 3)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.bar)
        self._btns = []
        self._cur = -1
        for i, text in enumerate(options):
            b = _ChoiceButton(text, icons[i] if icons else None)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=i: self._pick(k))
            h.addWidget(b, 1)
            self._btns.append(b)
        self.setCurrent(current)

    @staticmethod
    def match(*bars: "NAGOChoiceBar") -> None:
        """Make bars of the same width line up segment for segment. Each
        segment is sized partly by its label ("MangoHud" wider than "Off"),
        so stacked bars with different labels drifted apart. Giving segment
        i of every bar the widest segment i's width as its minimum makes the
        layouts see identical buttons, hence identical geometry. Not plain
        equal widths: three equal thirds clip "MangoHud" in the Edit dialog."""
        for i in range(min(len(b._btns) for b in bars)):
            w = max(b._btns[i].sizeHint().width() for b in bars)
            for b in bars:
                b._btns[i].setMinimumWidth(w)

    def _pick(self, k: int):
        changed = k != self._cur
        self.setCurrent(k)                  # a click on the chosen one keeps it chosen
        if changed:
            self.changed.emit(k)

    def setCurrent(self, k: int):
        self._cur = k
        for i, b in enumerate(self._btns):
            b.setChecked(i == k)

    def current(self) -> int:
        return self._cur

    def button(self, k: int) -> QPushButton:
        return self._btns[k]

    def restyle(self):
        _v2_segbar_restyle(self.bar)
        for button in self._btns:
            button.restyle()


# Edit-dialog banner art, reduced to what the banner can show (with 2x zoom
# headroom) so opening the dialog doesn't decode a full 3840 px hero every
# time (~100 ms for a 4K PNG) and every repaint doesn't smooth-scale it.
# Memory: the last few, for reopening the same entries. Disk: one small PNG
# per hero and size under the thumbnail cache (its own folder — the card
# cache's prune only looks at its top level), newest _HERO_CACHE_KEEP kept.
_HERO_MEM: "collections.OrderedDict" = collections.OrderedDict()
_HERO_MEM_MAX = 8
_HERO_CACHE_DIR = THUMB_CACHE / "heroes"
_HERO_CACHE_KEEP = 48


def _hero_cache_write(img: "QImage", dest: Path) -> None:
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".new")
        if img.save(str(tmp), "PNG"):
            os.replace(tmp, dest)
        files = []
        for f in dest.parent.glob("*.png"):
            try:
                files.append((f.stat().st_mtime, f))
            except OSError:
                pass
        for _mt, f in sorted(files)[:-_HERO_CACHE_KEEP]:
            try:
                f.unlink()
            except OSError:
                pass
    except Exception:
        pass


class _HeroBanner(QWidget):
    """Edit dialog header: wide art across the top of the dialog with the
    name, stats and runner badges over a dark scrim.

    Source order: SteamGridDB hero → the game's cover → a flat placeholder.
    Zoom and vertical / horizontal position frame whichever image is
    showing; they are stored per game (banner_zoom / banner_pos /
    banner_pos_x) and change nothing else.
    The Artwork button swaps the text overlay for a small panel holding the
    framing sliders and the Change cover… / Change hero… / Reset actions."""
    framing_changed = pyqtSignal()
    HEIGHT = 200          # SteamGridDB hero aspect (1920x620) at 620 px wide
    RADIUS = 11           # dialogRoot radius 12 minus its 1 px border

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img  = QImage()
        self._zoom = 1.0
        self._pos  = 50.0
        self._pos_x = 50.0
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        _btn_css = ("QPushButton { background: rgba(20,20,24,0.62); color: #ffffff;"
                    " border: 1px solid rgba(255,255,255,0.18); border-radius: 8px;"
                    " padding: 0 12px; font-size: 13px; font-weight: 600; }"
                    "QPushButton:hover { background: rgba(40,40,46,0.80); }")
        self.artwork_btn = QPushButton("  Artwork", self)
        self.artwork_btn.setIcon(ph_icon("image", 16, "#ffffff"))
        _tight_btn(self.artwork_btn, 32)
        self.artwork_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.artwork_btn.setStyleSheet(_btn_css)
        self.artwork_btn.clicked.connect(self._toggle_panel)

        # Top-left strip: runner badge(s) | categories — filled in by GameDialog.
        self.top = QWidget(self)
        self.top.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.top_h = QHBoxLayout(self.top)
        self.top_h.setContentsMargins(0, 0, 0, 0)
        self.top_h.setSpacing(10)
        # The top of hero art is usually its brightest part (sky, snow) and
        # only gets a light shade, so the pills carry their own shadow. One
        # effect on the strip shadows every pill and the divider together,
        # including the category pills' hover-expand animation.
        _sh = QGraphicsDropShadowEffect(self.top)
        _sh.setBlurRadius(14)
        _sh.setOffset(0, 1)
        _sh.setColor(QColor(0, 0, 0, 170))
        self.top.setGraphicsEffect(_sh)

        # Text overlay (name / stats / stars) — filled in by GameDialog.
        self.info = QWidget(self)
        self.info.setObjectName("heroInfo")
        self.info.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.info_v = QVBoxLayout(self.info)
        self.info_v.setContentsMargins(0, 0, 0, 0)
        self.info_v.setSpacing(4)

        # Artwork panel.
        self.panel = QFrame(self)
        self.panel.setObjectName("heroPanel")
        self.panel.setStyleSheet(
            "QFrame#heroPanel { background: rgba(20,20,24,0.88);"
            " border: 1px solid rgba(255,255,255,0.14); border-radius: 10px; }"
            "QFrame#heroPanel QLabel { color: #d4d4d8; font-size: 13px;"
            " background: transparent; }"
            + _btn_css.replace("padding: 0 12px", "padding: 0 10px"))
        pv = QVBoxLayout(self.panel)
        pv.setContentsMargins(12, 10, 12, 10)
        pv.setSpacing(8)

        def _slider_row(text, lo, hi):
            row = QHBoxLayout()
            row.setSpacing(10)
            lbl = QLabel(text)
            lbl.setFixedWidth(72)
            sl = QSlider(Qt.Orientation.Horizontal)
            sl.setRange(lo, hi)
            sl.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(lbl)
            row.addWidget(sl, 1)
            pv.addLayout(row)
            return sl

        self.zoom_slider = _slider_row("Zoom", 100, 300)
        self.pos_slider  = _slider_row("Vertical", 0, 100)
        self.posx_slider = _slider_row("Horizontal", 0, 100)
        self.zoom_slider.valueChanged.connect(self._on_zoom)
        self.pos_slider.valueChanged.connect(self._on_pos)
        self.posx_slider.valueChanged.connect(self._on_pos_x)
        acts = QHBoxLayout()
        acts.setSpacing(6)
        # One "Change art…" opens the Game art window (cover, hero, icon).
        # hero_btn / icon_btn stay built for older wiring but are hidden.
        self.cover_btn = QPushButton("Change art…")
        self.hero_btn  = QPushButton("Change hero…")
        self.icon_btn  = QPushButton("Change icon…")   # History list icon
        self.reset_btn = QPushButton("Reset")
        for b in (self.cover_btn, self.hero_btn, self.icon_btn, self.reset_btn):
            b.setFixedHeight(28)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            acts.addWidget(b)
        acts.addStretch()
        pv.addLayout(acts)
        self.reset_btn.clicked.connect(lambda: self.setFraming(1.0, 50.0, emit=True, pos_x=50.0))
        self.panel.setMinimumWidth(300)
        self.panel.hide()
        self._sync_sliders()

    # ── state ────────────────────────────────────────────────────────────────
    def setImagePath(self, path: str):
        self._src = path if path and Path(path).exists() else ""
        self._full = False
        self._img = self._load(self._src) if self._src else QImage()
        self.update()

    @staticmethod
    def _dpr() -> float:
        try:
            return max([s.devicePixelRatio() for s in QApplication.screens()] or [1.0])
        except Exception:
            return 1.0

    def _need_scale(self, iw: int, ih: int, w: "int | None" = None) -> float:
        """Device pixels per source pixel at zoom 1 (cover-fit, as painted).
        Before the first show the width isn't known yet: assume a generous
        700 px (the dialog's banner is ~620)."""
        W = float(w or max(self.width(), 700))
        return max(W / max(1, iw), self.HEIGHT / max(1, ih)) * self._dpr()

    def _load(self, path: str) -> "QImage":
        from PyQt6.QtGui import QImageReader
        sz = QImageReader(path).size()
        if not sz.isValid():
            self._full = True
            return QImage(path)
        iw, ih = sz.width(), sz.height()
        f = self._need_scale(iw, ih) * 2.0          # 2x zoom stays crisp
        if f >= 0.85:                               # already about right
            self._full = True
            return QImage(path)
        tw = min(iw, (int(iw * f) + 63) // 64 * 64)
        try:
            st = os.stat(path)
        except OSError:
            self._full = True
            return QImage(path)
        key = (path, st.st_mtime_ns, st.st_size, tw)
        hit = _HERO_MEM.get(key)
        if hit is not None:
            _HERO_MEM.move_to_end(key)
            return hit
        dest = _HERO_CACHE_DIR / (hashlib.sha1(repr(key).encode()).hexdigest() + ".png")
        img = QImage(str(dest)) if dest.is_file() else QImage()
        if img.isNull():
            full = QImage(path)
            if full.isNull():
                return full
            img = full.scaledToWidth(tw, Qt.TransformationMode.SmoothTransformation)
            threading.Thread(target=_hero_cache_write, args=(img.copy(), dest),
                             name="nago-hero-cache", daemon=True).start()
        _HERO_MEM[key] = img
        while len(_HERO_MEM) > _HERO_MEM_MAX:
            _HERO_MEM.popitem(last=False)
        return img

    def _ensure_res(self) -> None:
        """Zoomed past the reduced copy's headroom, or the banner is wider
        than assumed: switch to the full image (once)."""
        if getattr(self, "_full", True) or not getattr(self, "_src", "") or self._img.isNull():
            return
        from PyQt6.QtGui import QImageReader
        sz = QImageReader(self._src).size()
        if not sz.isValid():
            return
        need = self._need_scale(sz.width(), sz.height(), self.width() or None) \
            * self._zoom * sz.width()
        if need > self._img.width() * 1.02:
            full = QImage(self._src)
            if not full.isNull():
                self._img, self._full = full, True
                self.update()

    def setFraming(self, zoom: float, pos: float, emit: bool = False,
                   pos_x: float | None = None):
        self._zoom = min(3.0, max(1.0, float(zoom or 1.0)))
        self._ensure_res()
        self._pos  = min(100.0, max(0.0, float(50.0 if pos is None else pos)))
        if pos_x is not None:
            self._pos_x = min(100.0, max(0.0, float(pos_x)))
        self._sync_sliders()
        self.update()
        if emit:
            self.framing_changed.emit()

    def zoom(self) -> float:
        return round(self._zoom, 3)

    def pos(self) -> float:
        return round(self._pos, 2)

    def pos_x(self) -> float:
        return round(self._pos_x, 2)

    def _sync_sliders(self):
        for sl, v in ((self.zoom_slider, round(self._zoom * 100)),
                      (self.pos_slider, round(self._pos)),
                      (self.posx_slider, round(self._pos_x))):
            sl.blockSignals(True)
            sl.setValue(int(v))
            sl.blockSignals(False)

    def _on_zoom(self, v):
        self._zoom = v / 100.0
        self._ensure_res()
        self.update()
        self.framing_changed.emit()

    def _on_pos(self, v):
        self._pos = float(v)
        self.update()
        self.framing_changed.emit()

    def _on_pos_x(self, v):
        self._pos_x = float(v)
        self.update()
        self.framing_changed.emit()

    def _toggle_panel(self):
        show = not self.panel.isVisible()
        self.panel.setVisible(show)
        self.info.setVisible(not show)
        self.top.setVisible(not show)
        self.artwork_btn.setText("  Done" if show else "  Artwork")
        self.artwork_btn.setIcon(ph_icon("check" if show else "image", 16, "#ffffff"))

    # ── layout / paint ───────────────────────────────────────────────────────
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._ensure_res()
        w = self.width()
        bw = self.artwork_btn.sizeHint().width()
        # Everything on the banner shares one 20 px inset: the strip, the
        # Artwork button, the panel and the name/stats block below.
        self.artwork_btn.setGeometry(w - bw - 20, 16, bw, 32)
        self.top.setGeometry(20, 16, max(0, w - bw - 20 - 12 - 20), 32)
        self.relayout()
        self.panel.adjustSize()
        self.panel.move(20, 16)

    def relayout(self):
        w, h = self.width(), self.height()
        ih = self.info.sizeHint().height()
        self.info.setGeometry(20, h - ih - 12, w - 40, ih)

    def _clip_path(self) -> QPainterPath:
        w, h, r = float(self.width()), float(self.height()), float(self.RADIUS)
        pp = QPainterPath()
        pp.moveTo(0, h)
        pp.lineTo(0, r)
        pp.arcTo(0, 0, r * 2, r * 2, 180, -90)
        pp.lineTo(w - r, 0)
        pp.arcTo(w - r * 2, 0, r * 2, r * 2, 90, -90)
        pp.lineTo(w, h)
        pp.closeSubpath()
        return pp

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setClipPath(self._clip_path())
        W, H = float(self.width()), float(self.height())
        lt = _current_theme() == "light"
        if self._img.isNull():
            app = QApplication.instance()
            acc = QColor((app.property("nagoAccent") or "#6366f1") if app else "#6366f1")
            g = QLinearGradient(0, 0, W, H)
            c1 = QColor(acc); c1.setAlphaF(0.55)
            g.setColorAt(0.0, c1)
            g.setColorAt(1.0, QColor(_tint("#18181b")))
            p.fillRect(self.rect(), QColor(_tint("#1f1f24")))
            p.fillRect(self.rect(), g)
        else:
            iw, ih = float(self._img.width()), float(self._img.height())
            s0 = max(W / iw, H / ih)
            z = self._zoom
            # Same anchor maths on both axes: the focus point (pos % of the
            # banner) stays put while zooming, and at zoom 1 the image edge
            # sits pos % of the way through its overflow. At 50/50 this is
            # exactly the old centred-x behaviour.
            oy = H * self._pos / 100.0
            y0 = (H - ih * s0) * self._pos / 100.0
            ox = W * self._pos_x / 100.0
            x0 = (W - iw * s0) * self._pos_x / 100.0
            dw, dh = iw * s0 * z, ih * s0 * z
            x = ox + (x0 - ox) * z
            y = oy + (y0 - oy) * z
            p.drawImage(QRectF(x, y, dw, dh), self._img)
        # Scrim — dark towards the bottom so white text reads on any art. In
        # the dark theme it lands on the dialog colour, so the banner melts
        # into the body; the light theme keeps it dark (white text) but
        # translucent, so the art still shows through.
        end = QColor(DARK_TOKENS["__T_DIALOG_BG__"]) if not lt else QColor(18, 18, 22, 200)
        mid = QColor(end); mid.setAlphaF(0.72 if not lt else 0.55)
        clear = QColor(end); clear.setAlphaF(0.0)
        # Light top shade so the badges and the Artwork button hold up on
        # bright art.
        tg = QLinearGradient(0, 0, 0, H * 0.35)
        tg.setColorAt(0.0, QColor(0, 0, 0, 90))
        tg.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(self.rect(), tg)
        sg = QLinearGradient(0, 0, 0, H)
        sg.setColorAt(0.30, clear)
        sg.setColorAt(0.72, mid)
        sg.setColorAt(1.0, end)
        p.fillRect(self.rect(), sg)
        p.end()
