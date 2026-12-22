"""Custom combobox (NAGOComboBox) and the Proton picker panes."""

import re
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QColor, QCursor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionComboBox,
    QStylePainter, QVBoxLayout, QWidget,
)

from .config import browse_dir, remember_browse_dir
from .gog import SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL
from .theme import _accent_text, _t, DARK_TOKENS, LIGHT_TOKENS
from .icons import ph_icon
from .widgets_base import _HairLine, NAGOSmoothScroller
from .proton import (
    _COMBO_DETAIL_ROLE, _COMBO_DETAIL_WARN_ROLE, _COMBO_FAM_ROLE, _COMBO_PAIR_ROLE,
    _COMBO_SEP, _invalidate_proton_cache, _merge_latest_links,
    _proton_missing_label, _proton_pretty, _proton_value_is_missing,
    find_proton_installations, find_system_wine,
)
from . import tooltips as tips
from .optiscaler import asi_loader_file


# ── Combo separator delegate ───────────────────────────────────────────────────
# Qt's QAbstractItemView::separator QSS rule is unreliable on Linux — the style
# engine often ignores it entirely. This delegate draws separators manually.
# ── Custom ComboBox with styled popup ─────────────────────────────────────────
# Item icons in NAGOComboBox popups (e.g. the Add Game launcher dropdown).
_COMBO_ICON_PX = 18


class _ComboItemLabel(QLabel):
    """Popup item row — a QLabel that additionally paints an accent checkmark
    on the right when it represents the combo's current selection. Painted, not
    a glyph, so it stays crisp at any DPR and needs no font lookups."""
    def __init__(self, text: str, checked: bool = False,
                 detail: str = "", warn: bool = False):
        super().__init__(text)
        self._checked = checked
        self._detail = detail or ""
        self._warn = warn
        self._detail_x = None   # set by the popup: shared column start
        self._icon = None       # QIcon painted in the left margin, if the item has one

    def detail_font(self) -> QFont:
        f = QFont(self.font())
        f.setPixelSize(13)
        return f

    def detail_width(self) -> int:
        if not self._detail:
            return 0
        return QFontMetrics(self.detail_font()).horizontalAdvance(self._detail)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._icon is not None:
            s = _COMBO_ICON_PX
            p = QPainter(self)
            self._icon.paint(p, 12, (self.height() - s) // 2, s, s)
            p.end()
        if self._detail:
            # Muted second column. The popup sets _detail_x to one shared x
            # just past its longest name, so extras sit next to their names
            # and still line up; without it, right-aligned at the checkmark.
            p = QPainter(self)
            p.setFont(self.detail_font())
            p.setPen(QColor(_t("#fbbf24", "#92400e") if self._warn
                            else _t("#7e7e88", "#71717a")))
            if self._detail_x is not None:
                r = self.rect().adjusted(self._detail_x, 0, -30, 0)
                al = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            else:
                r = self.rect().adjusted(0, 0, -30, 0)
                al = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            p.drawText(r, int(al), self._detail)
            p.end()
        if not self._checked:
            return
        accent = QApplication.instance().property("nagoAccent") or "#4ade80"
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(accent), 2,
                      Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        cx = self.width() - 18
        cy = self.height() // 2
        path = QPainterPath()
        path.moveTo(cx - 5, cy)
        path.lineTo(cx - 1.5, cy + 3.5)
        path.lineTo(cx + 5, cy - 4)
        p.drawPath(path)
        p.end()


class _NAGOComboPopup(QFrame):
    """Floating popup for NAGOComboBox — rounded, dark, matches option-C mockup."""
    item_selected = pyqtSignal(int)  # model row index

    _SHADOW = 8  # shadow radius in pixels
    _ROW_H = 36  # item row height (px)
    _MAX_ROWS = 12  # visible item rows before the popup starts scrolling

    def __init__(self, combo: "NAGOComboBox"):
        super().__init__(combo.window(), Qt.WindowType.Popup)
        self._combo = combo
        self.setObjectName("nagoComboPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        s = self._SHADOW
        lyt = QVBoxLayout(self)
        lyt.setContentsMargins(s, s, s, s)
        lyt.setSpacing(0)
        # Rows live inside a scroll area so a long list (games + tools + steam +
        # customs) can't grow taller than the screen. Under _MAX_ROWS the
        # scrollbar never appears and it looks identical to a plain popup.
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("transparentBg")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._content = QWidget()
        self._content.setObjectName("transparentBg")
        self._clyt = QVBoxLayout(self._content)
        # Uniform 6px inset on all four sides so hover/selection pills sit the
        # same distance from the frame edge top, bottom, left, and right.
        self._clyt.setContentsMargins(6, 6, 6, 6)
        self._clyt.setSpacing(0)
        self._scroll.setWidget(self._content)
        lyt.addWidget(self._scroll)
        self._smooth = NAGOSmoothScroller(self._scroll)
        self._rows: list[QWidget] = []
        self._build()

    def hideEvent(self, event):
        # A Qt.Popup hides itself on outside-click, and item clicks call
        # self.hide() directly — neither goes through combo.hidePopup(), so
        # notify the combo here to un-flip the chevron / drop the open border.
        try:
            self._combo._set_open(False)
        except RuntimeError:
            pass  # combo already destroyed
        super().hideEvent(event)

    def paintEvent(self, event):
        s = self._SHADOW
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Draw layered shadow rings
        rect = QRectF(self.rect()).adjusted(s, s, -s, -s)
        for i in range(s, 0, -1):
            alpha = int(55 * (1 - i / s) ** 2)
            shadow_rect = rect.adjusted(-i, -i, i, i)
            shadow_path = QPainterPath()
            shadow_path.addRoundedRect(shadow_rect, 10 + i * 0.5, 10 + i * 0.5)
            painter.fillPath(shadow_path, QColor(0, 0, 0, alpha))
        # Draw main background
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        painter.fillPath(path, QColor(_t("#2a2a30", "#ffffff")))
        painter.setPen(QPen(QColor(_t("#3d3d43", "#c8c8d0")), 1))
        painter.drawPath(path)
        painter.end()

    def _build(self):
        combo = self._combo
        model = combo.model()
        self._focusable: list[int] = []  # model rows that are selectable
        for row in range(model.rowCount()):
            idx = model.index(row, 0)
            is_sep = idx.data(Qt.ItemDataRole.AccessibleDescriptionRole) == "separator"
            if is_sep:
                sep = QFrame()
                sep.setFixedHeight(9)
                sep.setObjectName("transparentBg")
                line = _HairLine(sep)
                line.setFrameShape(QFrame.Shape.HLine)
                line.setObjectName("comboSepLine")
                line.setGeometry(8, 4, 9999, 1)
                self._clyt.addWidget(sep)
                self._rows.append(None)
            else:
                text = idx.data(Qt.ItemDataRole.DisplayRole) or ""
                is_cur = (row == combo.currentIndex())
                is_disabled = not (model.flags(idx) & Qt.ItemFlag.ItemIsEnabled)
                detail = idx.data(_COMBO_DETAIL_ROLE) or ""
                if detail:
                    text = text.partition(_COMBO_SEP)[0]
                item = _ComboItemLabel(text, checked=is_cur, detail=detail,
                                       warn=bool(idx.data(_COMBO_DETAIL_WARN_ROLE)))
                # Right margin reserves the checkmark zone on every row so text
                # alignment is uniform and never underlaps the check. The detail
                # column's x is set after all rows exist (below). An item icon
                # sits in the left margin, so its text starts past it.
                icon = idx.data(Qt.ItemDataRole.DecorationRole)
                left = 12
                if isinstance(icon, QIcon) and not icon.isNull():
                    item._icon = icon
                    left = 12 + _COMBO_ICON_PX + 8
                item.setContentsMargins(left, 7, 30, 7)
                item.setFixedHeight(self._ROW_H)
                if is_disabled:
                    item.setObjectName("comboItemDisabled")
                else:
                    item.setStyleSheet(self._item_style(is_cur, False))
                item.setProperty("row", row)
                item.setProperty("disabled", is_disabled)
                item.installEventFilter(self)
                self._clyt.addWidget(item)
                self._rows.append(item)
                if not is_disabled:
                    self._focusable.append(row)

        # Detail column: one x for every row, at least 24 px past the longest
        # name among rows that have a detail. showUnder() moves it right once
        # the popup's width is known, so the block hugs the checkmark zone.
        _named = [it for it in self._rows if it is not None and it._detail]
        if _named:
            for it in _named:
                it.ensurePolished()
            _nx = max(it.contentsMargins().left() + it.fontMetrics().horizontalAdvance(it.text())
                      for it in _named)
            for it in _named:
                it._detail_x = _nx + 24

        # keyboard cursor starts at current index
        cur = combo.currentIndex()
        self._kbd_row = cur if cur in self._focusable else (self._focusable[0] if self._focusable else -1)

    def _item_style(self, is_cur: bool, is_kbd: bool) -> str:
        """One source of truth for popup item inline styles (current-selection
        accent pill, keyboard/hover pill, plain). Previously triplicated across
        _build / _set_kbd_highlight / eventFilter with drift risk."""
        accent = QApplication.instance().property("nagoAccent") or "#4ade80"
        col = _accent_text(accent) if is_cur else _t("#e4e4e7", "#18181b")
        if is_kbd:
            return (f"color: {col}; font-size: 14px; "
                    f"background: {_t('#3d3d42', '#e8e8ec')}; border-radius: 6px;")
        if is_cur:
            c = QColor(accent)
            return (f"color: {col}; font-size: 14px; "
                    f"background: rgba({c.red()}, {c.green()}, {c.blue()}, 26); "
                    f"border-radius: 6px;")
        return f"color: {col}; font-size: 14px; background: transparent; border-radius: 0;"

    def _set_kbd_highlight(self, row: int):
        """Move keyboard highlight to the given row and scroll it into view."""
        target = None
        for item in self._rows:
            if item is None or item.property("disabled"):
                continue
            r = item.property("row")
            is_cur = (r == self._combo.currentIndex())
            is_kbd = (r == row)
            if is_kbd:
                target = item
            item.setStyleSheet(self._item_style(is_cur, is_kbd))
        self._kbd_row = row
        if target is not None:
            self._scroll.ensureWidgetVisible(target, 0, 0)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Enter and not obj.property("disabled"):
            row = obj.property("row")
            self._set_kbd_highlight(row)
        elif event.type() == QEvent.Type.Leave and not obj.property("disabled"):
            row = obj.property("row")
            is_cur = (row == self._combo.currentIndex())
            obj.setStyleSheet(self._item_style(is_cur, False))
        elif event.type() == QEvent.Type.MouseButtonPress and not obj.property("disabled"):
            self.item_selected.emit(obj.property("row"))
            self.hide()
        return False

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.hide()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._kbd_row >= 0:
                self.item_selected.emit(self._kbd_row)
            self.hide()
        elif key == Qt.Key.Key_Down:
            idx = self._focusable.index(self._kbd_row) if self._kbd_row in self._focusable else -1
            if idx < len(self._focusable) - 1:
                self._set_kbd_highlight(self._focusable[idx + 1])
        elif key == Qt.Key.Key_Up:
            idx = self._focusable.index(self._kbd_row) if self._kbd_row in self._focusable else len(self._focusable)
            if idx > 0:
                self._set_kbd_highlight(self._focusable[idx - 1])
        else:
            super().keyPressEvent(event)

    def showUnder(self, combo: "NAGOComboBox"):
        s = self._SHADOW
        gpos = combo.mapToGlobal(combo.rect().bottomLeft())
        # Popup width: wide enough to fit the longest item's text without
        # clipping, never narrower than the combo itself. Previously pinned
        # to combo.width(), which truncated long runner/version labels
        # (e.g. "Proton-CachyOS Latest (11.0-20260703-slr)").
        fm = QFontMetrics(self.font())
        content_needed = 0
        for item in self._rows:
            if item is None:  # separator row, no text
                continue
            # +12 left / +30 right matches the row's own setContentsMargins
            # in _build() (right side reserves the checkmark zone).
            if item._detail_x is not None:
                content_needed = max(content_needed,
                                     item._detail_x + item.detail_width() + 30 + 8)
            else:
                content_needed = max(content_needed,
                                     fm.horizontalAdvance(item.text()) + 12 + 30)
        # +12: the content layout's own 6 px side margins (_clyt), which the
        # rows sit inside — left out, the longest row came up 12 px short.
        popup_w = max(combo.width(), content_needed + 12) + s * 2
        screen = combo.screen() if hasattr(combo, "screen") else QApplication.primaryScreen()
        if screen is not None:
            # Leave a small margin so the popup never touches the screen edge.
            popup_w = min(popup_w, screen.availableGeometry().width() - 16)
        # Push the detail block right: one shared left edge, the longest
        # detail ending at the checkmark zone. Never left of its minimum
        # (24 px past the longest name, set in _build).
        _det = [it for it in self._rows if it is not None and it._detail_x is not None]
        if _det:
            _row_w = popup_w - s * 2 - 12
            _dmax = max(it.detail_width() for it in _det)
            _x = max(_det[0]._detail_x, _row_w - 30 - 8 - _dmax)   # 8: gap to the check
            for it in _det:
                it._detail_x = _x
        self.setFixedWidth(popup_w)
        # Clamp the scroll viewport to whatever room is actually left below the
        # combo on its own screen, not a hardcoded row count — a tall monitor
        # can show more than _MAX_ROWS comfortably, a short one may not fit
        # _MAX_ROWS at all. Under the limit it shows everything with no
        # scrollbar; over it, the list scrolls and the popup stops growing
        # a fixed 8px short of the screen's bottom edge.
        content_h = self._content.sizeHint().height()
        if screen is not None:
            avail_below = screen.availableGeometry().bottom() - gpos.y() - s - 8
            max_h = max(avail_below, self._ROW_H)  # never collapse below one row
        else:
            max_h = self._MAX_ROWS * self._ROW_H  # no screen info — fall back to the old cap
        self._scroll.setFixedHeight(min(content_h, max_h))
        self.adjustSize()
        self.move(gpos.x() - s, gpos.y() - s + 2)
        self.show()
        self.raise_()
        # Scroll kbd highlight into view
        if self._kbd_row >= 0 and self._kbd_row < len(self._rows):
            item = self._rows[self._kbd_row]
            if item:
                self._set_kbd_highlight(self._kbd_row)


class _AdaptiveStack(QStackedWidget):
    """QStackedWidget that sizes to the current page only.
    The default implementation returns the maximum sizeHint across all pages,
    which leaves a gap when switching from a tall page (Import) to a short one
    (Native/Proton). Overriding sizeHint and minimumSizeHint to use the current
    page's hint fixes the layout jump without any external coordination."""
    def sizeHint(self):
        w = self.currentWidget()
        return w.sizeHint() if w else super().sizeHint()

    def minimumSizeHint(self):
        w = self.currentWidget()
        return w.minimumSizeHint() if w else super().minimumSizeHint()


class NAGOComboBox(QComboBox):

    """Drop-in QComboBox replacement with a fully styled custom popup."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("dlgCombo")
        self._popup: _NAGOComboPopup | None = None
        self._open = False  # popup visible — drives chevron flip + QSS border

    def paintEvent(self, event):
        # QComboBox's own paint, but the text ends in "…" when it doesn't
        # fit — the stock one cut a long title off mid-letter.
        sp = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        sp.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, opt,
                                            QStyle.SubControl.SC_ComboBoxEditField, self)
        if field.width() > 0:
            opt.currentText = self.fontMetrics().elidedText(
                opt.currentText, Qt.TextElideMode.ElideRight, field.width())
        sp.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, opt)
        sp.end()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Chevron only — no divider line (dated). Bolder 2px stroke; flips to
        # point up and takes the accent color while the popup is open; brightens
        # on hover. Colors are theme-aware via _t().
        if self._open:
            accent = QApplication.instance().property("nagoAccent") or "#4ade80"
            col = QColor(accent)
        elif self.underMouse() and self.isEnabled():
            col = QColor(_t("#c8c8d0", "#3d3d46"))
        else:
            col = QColor(_t("#9a9aa5", "#6b6b75"))
        cx = self.width() - 18
        cy = self.height() // 2
        painter.setPen(QPen(col, 2,
                            Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap,
                            Qt.PenJoinStyle.RoundJoin))
        d = -1 if self._open else 1  # flip vertically when open
        path = QPainterPath()
        path.moveTo(cx - 4.5, cy - 2 * d)
        path.lineTo(cx,       cy + 2 * d)
        path.lineTo(cx + 4.5, cy - 2 * d)
        painter.drawPath(path)
        painter.end()

    def _set_open(self, is_open: bool):
        """Track popup visibility: repaint the chevron and flip the comboOpen
        dynamic property so QSS can show an accent border while open."""
        if self._open == is_open:
            return
        self._open = is_open
        self.setProperty("comboOpen", is_open)
        st = self.style()
        st.unpolish(self)
        st.polish(self)
        self.update()

    def _live_popup(self):
        """The popup if it still exists. It is parented to the combo's window,
        and a combo can outlive that window — the Settings page moves between
        the Settings dialog and the main window — so the popup may have been
        destroyed with the old window while we still hold the Python wrapper."""
        p = self._popup
        if p is None:
            return None
        from PyQt6 import sip as _sip
        if _sip.isdeleted(p):
            self._popup = None
            return None
        return p

    def showPopup(self):
        old = self._live_popup()
        if old is not None:
            old.hide()
            old.deleteLater()
        self._popup = _NAGOComboPopup(self)
        self._popup.item_selected.connect(self._on_item_selected)
        self._set_open(True)
        self._popup.showUnder(self)

    def hidePopup(self):
        p = self._live_popup()
        if p is not None:
            p.hide()
        self._set_open(False)
        super().hidePopup()

    def _on_item_selected(self, row: int):
        if self.itemData(row) is None:  # separator — skip
            return
        self.setCurrentIndex(row)


class ComboSeparatorDelegate(QStyledItemDelegate):
    SEP_HEIGHT = 9
    LINE_COLOR = QColor("#3a3a42")

    def paint(self, painter, option, index):
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole) == "separator":
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.fillRect(option.rect, QColor(_t("#141417", "#f8f8fa")))
            y = option.rect.center().y()
            x1 = option.rect.left()  + 10
            x2 = option.rect.right() - 10
            painter.setPen(QPen(QColor(_t(self.LINE_COLOR.name(), self.LINE_COLOR.name())), 1))
            painter.drawLine(x1, y, x2, y)
            painter.restore()
        else:
            super().paint(painter, option, index)

    def sizeHint(self, option, index):
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole) == "separator":
            from PyQt6.QtCore import QSize
            return QSize(0, self.SEP_HEIGHT)
        return super().sizeHint(option, index)


# ── Proton picker: two-pane popup ─────────────────────────────────────────────
# Families on the left, the active family's builds on the right, a line about
# the family under them. The combo's own model stays the single source of
# truth — the popup only groups its rows and calls setCurrentIndex, so every
# existing path (custom picker, missing build, rescan, saving) is untouched.
# Grouping comes from data already on each row:
#   • UMU_DEFAULT_SENTINEL / "GE-Proton"  → Automatic
#   • SYSTEM_WINE_SENTINEL                → System Wine (Tool rows only)
#   • _COMBO_FAM_ROLE 0–5 (_proton_pretty) → GE-Proton, Valve Proton, CachyOS,
#     Wineland, UMU-Proton, Other (unrecognised folders, by folder name)
#   • a "custom" detail or "__custom__"   → Custom
# A row matching none of these lands in Other, so nothing can go missing.
_PP_FAMILIES = (
    ("auto",  "Automatic",    "umu-launcher fetches and updates these itself."),
    (0,       "GE-Proton",    "GloriousEggroll's Proton, with extra game fixes and media codecs."),
    (1,       "Valve Proton", "Valve's own builds, the ones Steam uses."),
    (2,       "CachyOS",      "CachyOS's Proton, with performance patches."),
    (3,       "Wineland",     "Based on CachyOS's Proton, with native Wayland on by default."),
    (4,       "UMU-Proton",   "umu-launcher's Proton, installed on this system."),
    (5,       "Other",        "Builds NAGO doesn't recognise, shown by folder name."),
    ("wine",  "System Wine",  "The Wine installed on your system."),
    ("custom","Custom",       "Builds you picked by folder."),
)
# Family name prefixes dropped from a build's name inside its pane.
_PP_STRIP = {0: ("GE-Proton",), 1: ("Proton",), 2: ("CachyOS",), 3: ("Wineland",), 4: ("UMU-Proton",)}
_PP_DATE_RE = re.compile(r"^\d{1,2} [A-Z][a-z]{2}(?: \d{4})?$")
_PP_TAG_NOTES = {"v3": "v3 builds need a CPU with AVX2.",
                 "SLR": "SLR builds run inside Steam's Linux Runtime."}


def _pp_split_detail(detail: str):
    """'latest · 15 Oct · v3 · SLR' → ([('Latest','latest'), ('v3',''), ('SLR','')], '15 Oct')."""
    pills, date = [], ""
    for tok in (t.strip() for t in (detail or "").split("·")):
        if not tok:
            continue
        low = tok.lower()
        if _PP_DATE_RE.match(tok):
            date = tok
        elif low in ("auto", "custom"):
            continue                       # the family already says it
        elif low == "latest":
            pills.append(("Latest", "latest"))
        elif low == "beta":
            pills.append(("Beta", "beta"))
        elif low == "missing":
            pills.append(("Missing", "warn"))
        elif low == "stable":
            pills.append(("Stable", ""))
        else:
            pills.append((tok, ""))
    return pills, date


def _pp_family_of(data, fam, detail) -> object:
    if data in (UMU_DEFAULT_SENTINEL, "GE-Proton"):
        return "auto"
    if data == SYSTEM_WINE_SENTINEL:
        return "wine"
    if data == "__custom__" or "custom" in [t.strip().lower() for t in (detail or "").split("·")]:
        return "custom"
    if isinstance(fam, int) and 0 <= fam <= 5:
        return fam
    return 5


class _PPRow(QWidget):
    """One painted row of the two-pane popup (a family or a build)."""
    clicked = pyqtSignal()
    hovered = pyqtSignal()
    H = 38

    _fonts = None       # (name, name_bold, small, pill) — shared, made once

    @classmethod
    def _font_set(cls, base: QFont):
        if cls._fonts is None or cls._fonts[0] != base.key():
            # Sized up from the first cut (14/12/11): counts and dates were
            # hard to read at 12 px in a muted grey.
            f = QFont(base); f.setPixelSize(15)
            fb = QFont(f); fb.setWeight(QFont.Weight.DemiBold)
            sm = QFont(base); sm.setPixelSize(13)
            pf = QFont(base); pf.setPixelSize(13); pf.setWeight(QFont.Weight.DemiBold)
            cls._fonts = (base.key(), f, fb, sm, pf,
                          QFontMetrics(f), QFontMetrics(fb), QFontMetrics(sm), QFontMetrics(pf))
        return cls._fonts[1:]

    def __init__(self, text, count="", pills=(), date="", current=False,
                 marker=False, icon="", disabled=False, parent=None):
        super().__init__(parent)
        self._icon_pm = None
        self.text, self.count, self.pills, self.date = text, count, list(pills), date
        self.current, self.marker, self.icon, self.disabled = current, marker, icon, disabled
        self.hot = False        # hover / keyboard
        self.ok = False         # green check at the right end (e.g. "installed")
        self.active = False     # the family whose builds are showing
        self.setFixedHeight(self.H)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor if disabled else Qt.CursorShape.PointingHandCursor)

    def _repaint_icon(self):
        if self._icon_pm is not None:
            self._icon_pm = None
            self.update()

    def enterEvent(self, e):
        if not self.disabled:
            self.hovered.emit()
        super().enterEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and not self.disabled:
            self.clicked.emit()
        super().mousePressEvent(e)

    def _pill_w(self, fm, t):
        return fm.horizontalAdvance(t) + 14

    def needed_width(self) -> int:
        f, fb, sm, pf, fm, fbm, smm, pfm = self._font_set(self.font())
        w = fbm.horizontalAdvance(self.text) + 10 + 24 + 12
        w += sum(self._pill_w(pfm, t) + 5 for t, _k in self.pills)
        if self.date or self.count:
            w += smm.horizontalAdvance(self.date or self.count) + 12
        return w + 8

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        accent = QColor(QApplication.instance().property("nagoAccent") or "#4ade80")
        if self.current:
            bg = QColor(accent); bg.setAlpha(34)
        elif self.hot or self.active:
            bg = QColor(_t("#3a3a40", "#e8e8ec"))
        else:
            bg = None
        if bg is not None:
            path = QPainterPath(); path.addRoundedRect(r, 6, 6)
            p.fillPath(path, bg)
        x = 10.0
        # Leading slot: check (current build), folder icon, or nothing.
        if self.current:
            pen = QPen(accent, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            cy = r.center().y()
            path = QPainterPath()
            path.moveTo(x + 1, cy); path.lineTo(x + 5, cy + 4); path.lineTo(x + 12, cy - 4)
            p.drawPath(path)
            x += 22
        elif self.icon:
            if self._icon_pm is None:
                self._icon_pm = ph_icon(self.icon, 16).pixmap(16, 16)
            p.drawPixmap(int(x), int(r.center().y() - 8), self._icon_pm)
            x += 24
        elif self.marker is not None and self.marker is not False:
            x += 22 if self.marker == "indent" else 0
        # Name
        f0, fb, sm, pf, fm0, fbm, smm, pfm = self._font_set(self.font())
        f, fm = (fb, fbm) if (self.current or self.active) else (f0, fm0)
        p.setFont(f)
        if self.disabled:
            col = QColor(_t(DARK_TOKENS["__T_TEXT_DISABLED__"], LIGHT_TOKENS["__T_TEXT_DISABLED__"]))
        elif self.current:
            col = QColor(_t("#f4f4f5", "#18181b"))
        else:
            col = QColor(_t("#e4e4e7", "#27272a") if (self.hot or self.active) else _t("#c8c8d0", "#3f3f46"))
        p.setPen(col)
        right = r.right() - 10
        if self.ok:
            pen = QPen(QColor(_t("#4ade80", "#16a34a")), 2.2, Qt.PenStyle.SolidLine,
                       Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            cy = r.center().y()
            path = QPainterPath()
            path.moveTo(right - 12, cy); path.lineTo(right - 8, cy + 4); path.lineTo(right - 1, cy - 4)
            p.drawPath(path)
            right -= 22
            p.setPen(col)
        # Right side: date / count, then pills leftwards.
        if self.date or self.count:
            p.setFont(sm)
            p.setPen(QColor(_t("#b4b4bd", "#52525b")))
            t = self.date or self.count
            tw = smm.horizontalAdvance(t)
            p.drawText(QRectF(right - tw, r.top(), tw, r.height()), int(Qt.AlignmentFlag.AlignVCenter), t)
            right -= tw + 12
        if self.marker is True:                 # family holding the current build
            p.setPen(Qt.PenStyle.NoPen); p.setBrush(accent)
            p.drawEllipse(QRectF(right - 6, r.center().y() - 3, 6, 6))
            right -= 14
        styles = {"latest": (_t("#1d3a2b", "#dcf5e6"), _t("#6fd39a", "#17703f")),
                  "beta":   (_t("#3d3017", "#fdf0d5"), _t("#f0bd5a", "#8a5a00")),
                  "warn":   (_t("#45201f", "#fde2e1"), _t("#f28b82", "#a61b1b")),
                  "":       (_t("#33333a", "#ececf0"), _t("#a1a1aa", "#52525b"))}
        for t, kind in reversed(self.pills):
            w = self._pill_w(pfm, t)
            pr = QRectF(right - w, r.center().y() - 10, w, 20)
            bgc, fgc = styles.get(kind, styles[""])
            path = QPainterPath(); path.addRoundedRect(pr, 5, 5)
            p.fillPath(path, QColor(bgc))
            p.setFont(pf); p.setPen(QColor(fgc))
            p.drawText(pr, int(Qt.AlignmentFlag.AlignCenter), t)
            right -= w + 5
        p.setFont(f); p.setPen(col)
        avail = max(0.0, right - x - 4)
        name = fm.elidedText(self.text, Qt.TextElideMode.ElideRight, int(avail))
        p.drawText(QRectF(x, r.top(), avail, r.height()), int(Qt.AlignmentFlag.AlignVCenter), name)
        p.end()


class _ProtonPanesPopup(QFrame):
    """The two-pane popup. Same window kind, shadow and frame as
    _NAGOComboPopup so it looks like every other NAGO dropdown.

    Built once when it opens: every family's page exists up front in a
    QStackedWidget and the window gets one size, the largest any family
    needs. Switching family is just a page flip — no widgets created, no
    window resize (resizing a translucent popup on each hover is what made
    the first version crawl on a real compositor)."""
    item_selected = pyqtSignal(int)
    _SHADOW = _NAGOComboPopup._SHADOW
    _LEFT_W = 190
    # What the panes are. A subclass swaps these for a different picker
    # (OptiScaler's DLL / ASI) and turns off the Custom pane.
    FAMILIES = _PP_FAMILIES
    NOTES_AS_TIPS = False   # True: family notes as tooltips on the left rows, not under the list
    STRIP = _PP_STRIP
    HAS_CUSTOM = True
    SHOW_COUNTS = True
    MIN_RIGHT_W = 260

    def _family_of(self, data, fam, detail):
        return _pp_family_of(data, fam, detail)
    _AIM_MS = 140       # only while the pointer heads right, towards the builds:
                        # a diagonal move then doesn't flip families on the way.
                        # Moving up/down the families switches at once.

    def __init__(self, combo: "NAGOComboBox"):
        super().__init__(combo.window(), Qt.WindowType.Popup)
        self._combo = combo
        self.setObjectName("nagoComboPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        s = self._SHADOW
        outer = QHBoxLayout(self)
        outer.setContentsMargins(s + 6, s + 6, s + 6, s + 6)
        outer.setSpacing(0)
        self._left = QWidget(); self._left.setObjectName("transparentBg")
        self._left.setFixedWidth(self._LEFT_W)
        self._llyt = QVBoxLayout(self._left)
        self._llyt.setContentsMargins(0, 0, 6, 0); self._llyt.setSpacing(0)
        outer.addWidget(self._left)
        # The families pane is a shade darker (painted in paintEvent) — that
        # edge is the divider now, so this 1 px spacer stays transparent.
        div = QFrame(); div.setFixedWidth(1)
        div.setStyleSheet("background: transparent;")
        outer.addWidget(div)
        self._div = div
        self._stack = QStackedWidget(); self._stack.setObjectName("transparentBg")
        outer.addWidget(self._stack, 1)
        self._aim_timer = QTimer(self); self._aim_timer.setSingleShot(True)
        self._aim_timer.timeout.connect(self._aim_switch)
        self._pending_fam = None
        self._last_pos = None
        self._group()
        self._build_left()
        self._build_pages()

    # ── data ──
    def _group(self):
        model = self._combo.model()
        self._fams: dict = {}
        cur = self._combo.currentIndex()
        self._cur_fam = None
        for row in range(model.rowCount()):
            idx = model.index(row, 0)
            if idx.data(Qt.ItemDataRole.AccessibleDescriptionRole) == "separator":
                continue
            data = idx.data(Qt.ItemDataRole.UserRole)
            if data is None or data == "":
                continue                     # "No Proton found" placeholder
            text = idx.data(Qt.ItemDataRole.DisplayRole) or ""
            detail = idx.data(_COMBO_DETAIL_ROLE) or ""
            if detail:
                text = text.partition(_COMBO_SEP)[0]
            fam = self._family_of(data, idx.data(_COMBO_FAM_ROLE), detail)
            enabled = bool(model.flags(idx) & Qt.ItemFlag.ItemIsEnabled)
            self._fams.setdefault(fam, []).append(
                dict(row=row, text=text, detail=detail, data=data, enabled=enabled))
            if row == cur and data != "__custom__":
                self._cur_fam = fam
        if self.HAS_CUSTOM:
            self._fams.setdefault("auto", [])
            self._fams.setdefault("custom", [])
        if self._cur_fam is None:
            self._cur_fam = "auto" if self.HAS_CUSTOM else self.FAMILIES[0][0]

    def _display_name(self, fam, it) -> str:
        if it["data"] == "__custom__":
            return "Choose a folder…" if len(self._fams["custom"]) == 1 else "Choose another folder…"
        t = it["text"]
        for pre in self.STRIP.get(fam, ()):
            if t.startswith(pre + " ") and len(t) > len(pre) + 1:
                return t[len(pre) + 1:]
        return t

    # ── left pane ──
    def _build_left(self):
        self._fam_rows = {}
        names = dict((f, n) for f, n, _d in self.FAMILIES)
        order = [f for f, _n, _d in self.FAMILIES if f != "custom" and (self._fams.get(f) or f == "auto")]
        for fam in order:
            n = len([i for i in self._fams[fam] if i["data"] != "__custom__"])
            row = _PPRow(names[fam], count=str(n) if (n and self.SHOW_COUNTS) else "", marker=(fam == self._cur_fam) or None)
            self._wire_fam(row, fam)
            if self.NOTES_AS_TIPS:
                row.setToolTip(dict((f, d) for f, _n, d in self.FAMILIES).get(fam, ""))
            self._llyt.addWidget(row)
        if not self.HAS_CUSTOM:
            self._llyt.addStretch(1)
            self._fam_order = order
            return
        sep = QFrame(); sep.setFixedHeight(9); sep.setObjectName("transparentBg")
        line = _HairLine(sep); line.setFixedHeight(1); line.setGeometry(4, 4, self._LEFT_W - 14, 1)
        line.setStyleSheet(f"background: {_t('#3a3a42', '#e4e4e8')};")
        self._llyt.addWidget(sep)
        row = _PPRow("Custom", icon="folder", marker=("custom" == self._cur_fam) or None)
        self._wire_fam(row, "custom")
        self._llyt.addWidget(row)
        self._llyt.addStretch(1)
        # "N Proton builds found", at the foot of the families pane (it used
        # to sit under the picker in Edit Game and as a pill in Settings).
        found = getattr(self._combo, "found_text", "")
        if found:
            fl = QLabel(found)
            fl.setStyleSheet(f"color: {_t('#7e7e88', '#71717a')}; font-size: 13px;"
                             " background: transparent; padding: 8px 10px 4px 10px;")
            self._llyt.addWidget(fl)
        self._fam_order = order + ["custom"]

    def _wire_fam(self, row, fam):
        self._fam_rows[fam] = row
        row.clicked.connect(lambda f=fam: self._show_family(f, focus_right=False))
        row.hovered.connect(lambda f=fam: self._hover_family(f))

    def _hover_family(self, fam):
        pos = QCursor.pos()
        last, self._last_pos = self._last_pos, pos
        heading_right = (last is not None and pos.x() - last.x() > 2
                         and pos.x() - last.x() >= abs(pos.y() - last.y()))
        if heading_right:
            self._pending_fam = fam
            self._aim_timer.start(self._AIM_MS)
        else:
            self._aim_timer.stop()
            self._show_family(fam, focus_right=False)

    def _aim_switch(self):
        r = self._fam_rows.get(self._pending_fam)
        if r is not None and r.underMouse():
            self._show_family(self._pending_fam, focus_right=False)

    # ── right pane: one page per family, built once ──
    def _build_pages(self):
        names = dict((f, n) for f, n, _d in self.FAMILIES)
        descs = dict((f, d) for f, _n, d in self.FAMILIES)
        cur = self._combo.currentIndex()
        self._pages = {}
        head_css = (f"color: {_t('#a1a1aa', '#52525b')}; font-size: 13px; "
                    "font-weight: 700; letter-spacing: 1px; background: transparent;")
        note_css = f"color: {_t('#b4b4bd', '#52525b')}; font-size: 13px; background: transparent;"
        for fam in self._fam_order:
            page = QWidget(); page.setObjectName("transparentBg")
            pl = QVBoxLayout(page); pl.setContentsMargins(6, 0, 0, 0); pl.setSpacing(0)
            head = QLabel(names[fam].upper()); head.setStyleSheet(head_css)
            head.setContentsMargins(10, 8, 10, 6)
            pl.addWidget(head)
            scroll = QScrollArea(); scroll.setObjectName("transparentBg")
            scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            lst = QWidget(); lst.setObjectName("transparentBg")
            ll = QVBoxLayout(lst); ll.setContentsMargins(0, 0, 0, 0); ll.setSpacing(0)
            items = list(self._fams.get(fam, []))
            if fam == "custom":
                items.sort(key=lambda i: i["data"] == "__custom__")   # the action last
            rows, tags = [], set()
            for it in items:
                pills, date = _pp_split_detail(it["detail"])
                tags.update(t for t, _k in pills)
                is_action = it["data"] == "__custom__"
                r = _PPRow(self._display_name(fam, it), pills=pills, date=date,
                           current=(it["row"] == cur and not is_action),
                           icon="folder-open" if is_action else "",
                           marker="indent" if not is_action else None,
                           disabled=not it["enabled"])
                r.clicked.connect(lambda row=it["row"]: self._pick(row))
                r.hovered.connect(lambda rr=r: self._set_hot(rr))
                ll.addWidget(r)
                if it["enabled"]:
                    rows.append(r)
            ll.addStretch(1)
            scroll.setWidget(lst)
            pl.addWidget(scroll)
            # Inset rule between the builds and the note about them.
            rule = QWidget(); rule.setObjectName("transparentBg"); rule.setFixedHeight(13)
            rl_ = QHBoxLayout(rule); rl_.setContentsMargins(10, 6, 10, 6)
            line = _HairLine(); line.setFixedHeight(1)
            line.setStyleSheet(f"background: {_t('#3a3a42', '#e4e4e8')};")
            rl_.addWidget(line)
            pl.addWidget(rule)
            note_txt = "" if self.NOTES_AS_TIPS else descs[fam]   # what the family is
            extra = [_PP_TAG_NOTES[t] for t in ("v3", "SLR") if t in tags]   # requirements: kept
            if extra:
                note_txt = (note_txt + " " + " ".join(extra)).strip()
            note = QLabel(note_txt); note.setWordWrap(True); note.setStyleSheet(note_css)
            note.setContentsMargins(10, 2, 10, 2)
            pl.addWidget(note)
            rule.setVisible(bool(note_txt))
            note.setVisible(bool(note_txt))
            pl.addStretch(1)
            self._stack.addWidget(page)
            self._pages[fam] = dict(page=page, head=head, scroll=scroll, note=note,
                                    rows=rows, n=len(items))
        self._active = None
        self._build_rows = []

    def _show_family(self, fam, focus_right=True):
        if fam not in self._pages:
            return
        if self._active is not None and self._active != fam:
            for r in self._build_rows:
                if r.hot:
                    r.hot = False; r.update()
        if self._active != fam:
            for f, r in self._fam_rows.items():
                act = (f == fam)
                if r.active != act or r.hot:
                    r.active, r.hot = act, False
                    r.update()
            self._active = fam
            self._stack.setCurrentWidget(self._pages[fam]["page"])
        self._build_rows = self._pages[fam]["rows"]
        self._focus = "right" if (focus_right and self._build_rows) else "left"
        self._kbd = next((i for i, r in enumerate(self._build_rows) if r.current), 0)
        if self._focus == "right":
            self._set_hot(self._build_rows[self._kbd])

    def _set_hot(self, row):
        for r in self._build_rows:
            want = (r is row)
            if r.hot != want:
                r.hot = want
                r.update()
        if row in self._build_rows:
            self._kbd = self._build_rows.index(row)
            self._focus = "right"
            self._pages[self._active]["scroll"].ensureWidgetVisible(row, 0, 4)

    def _pick(self, row):
        self.item_selected.emit(row)
        self.hide()

    # ── geometry: once, for the largest family ──
    def _fit_once(self, combo, gpos):
        s = self._SHADOW
        rw = self.MIN_RIGHT_W
        for pg in self._pages.values():
            for r in pg["rows"]:
                rw = max(rw, r.needed_width())
        rw = min(rw, 440)
        width = max(combo.width(), self._LEFT_W + 1 + 6 + rw + 12) + s * 2
        screen = combo.screen() or QApplication.primaryScreen()
        if screen is not None:
            width = min(width, screen.availableGeometry().width() - 16)
        note_w = width - s * 2 - 12 - self._LEFT_W - 1 - 6
        left_h = self._left.sizeHint().height()
        cap = None
        if screen is not None:
            cap = max(screen.availableGeometry().bottom() - gpos.y() - s * 2 - 20, 6 * _PPRow.H)
        tallest = left_h
        for pg in self._pages.values():
            pg["note"].setFixedWidth(note_w)
            fixed = pg["head"].sizeHint().height() + 8 + (
                pg["note"].heightForWidth(note_w) + 13 if not pg["note"].isHidden() else 0)
            list_h = max(1, pg["n"]) * _PPRow.H
            want = fixed + list_h
            if cap is not None and want > cap:
                list_h = max(_PPRow.H, cap - fixed)
                want = fixed + list_h
            pg["scroll"].setFixedHeight(list_h)
            tallest = max(tallest, want)
        if cap is not None:
            tallest = min(tallest, max(cap, left_h))
        self.setFixedSize(width, tallest + s * 2 + 12)

    def showUnder(self, combo):
        s = self._SHADOW
        gpos = combo.mapToGlobal(combo.rect().bottomLeft())
        self._fit_once(combo, gpos)
        self._show_family(self._cur_fam, focus_right=True)
        self.move(gpos.x() - s, gpos.y() - s + 2)
        self.show()
        self.raise_()
        self.setFocus()

    # ── keyboard: ↑↓ within a pane, → / Enter into the builds, ← back, Esc ──
    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key.Key_Escape:
            self.hide(); return
        if self._focus == "left":
            i = self._fam_order.index(self._active)
            if k == Qt.Key.Key_Down and i < len(self._fam_order) - 1:
                self._show_family(self._fam_order[i + 1], focus_right=False)
            elif k == Qt.Key.Key_Up and i > 0:
                self._show_family(self._fam_order[i - 1], focus_right=False)
            elif k in (Qt.Key.Key_Right, Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._build_rows:
                self._set_hot(self._build_rows[self._kbd if self._kbd < len(self._build_rows) else 0])
            return
        if k == Qt.Key.Key_Down and self._kbd < len(self._build_rows) - 1:
            self._set_hot(self._build_rows[self._kbd + 1])
        elif k == Qt.Key.Key_Up and self._kbd > 0:
            self._set_hot(self._build_rows[self._kbd - 1])
        elif k == Qt.Key.Key_Left:
            for r in self._build_rows:
                if r.hot:
                    r.hot = False; r.update()
            self._focus = "left"
        elif k in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._build_rows:
            self._build_rows[self._kbd].clicked.emit()
        else:
            super().keyPressEvent(e)

    def hideEvent(self, event):
        try:
            self._combo._set_open(False)
        except RuntimeError:
            pass
        super().hideEvent(event)

    def paintEvent(self, event):
        _NAGOComboPopup.paintEvent(self, event)
        s = self._SHADOW
        rect = QRectF(self.rect()).adjusted(s, s, -s, -s)
        frame = QPainterPath()
        frame.addRoundedRect(rect, 10, 10)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setClipPath(frame)
        x = self._div.geometry().x() + 0.5
        p.fillRect(QRectF(rect.left(), rect.top(), x - rect.left(), rect.height()),
                   QColor(_t("#232328", "#f4f4f6")))
        p.setClipping(False)
        p.setPen(QPen(QColor(_t("#3d3d43", "#c8c8d0")), 1))   # frame back on top
        p.drawPath(frame)
        p.end()


class ProtonPanesCombo(NAGOComboBox):
    """NAGOComboBox whose popup is the two-pane Proton picker."""
    before_popup = None     # ProtonComboBox: re-read the installed builds first
    found_text = ""         # "N Proton builds found", shown at the foot of the popup

    def showPopup(self):
        if callable(self.before_popup):
            self.before_popup()
        old = self._live_popup()
        if old is not None:
            old.hide()
            old.deleteLater()
        self._popup = _ProtonPanesPopup(self)
        self._popup.item_selected.connect(self._on_item_selected)
        self._set_open(True)
        self._popup.showUnder(self)


class _OptiPanesPopup(_ProtonPanesPopup):
    """OptiScaler's load method: DLL names on one pane, ASI loader names on
    the other — the same two-pane picker as Proton's."""
    FAMILIES = (
        ("dll", "As a DLL", tips.OPTI_AS_DLL),
        ("asi", "ASI loader", tips.OPTI_AS_ASI),
    )
    STRIP = {"asi": ("ASI loader:", "ASI:")}
    HAS_CUSTOM = False
    SHOW_COUNTS = False
    NOTES_AS_TIPS = True
    _LEFT_W = 150
    MIN_RIGHT_W = 220

    def _family_of(self, data, fam, detail):
        return "asi" if str(data).startswith("asi:") else "dll"

    # Ultimate ASI Loader is a separate download (Settings -> Tools): the
    # ASI loader family gets a green check when it's installed, and is
    # greyed out, names and all, when it isn't. A saved ASI pick still
    # shows as the current one.
    # With the game set to Proton's OptiScaler (combo.proton_names set),
    # only the names in Proton's package are pickable, and no ASI loader.
    def _group(self):
        names = getattr(self._combo, "proton_names", None)
        self._asi_ok = names is None and asi_loader_file() is not None
        super()._group()
        if not self._asi_ok:
            for it in self._fams.get("asi", []):
                it["enabled"] = False
        if names is not None:
            for it in self._fams.get("dll", []):
                it["enabled"] = it["enabled"] and it["data"] in names

    def _build_left(self):
        super()._build_left()
        row = self._fam_rows.get("asi")
        if row is not None:
            row.ok = self._asi_ok
            row.disabled = not self._asi_ok
            row.setCursor(Qt.CursorShape.PointingHandCursor if self._asi_ok
                          else Qt.CursorShape.ArrowCursor)
            row.setToolTip(tips.OPTI_AS_ASI if self._asi_ok else
                           "Proton's OptiScaler can't load through an ASI loader."
                           if getattr(self._combo, "proton_names", None) is not None else
                           "Ultimate ASI Loader isn't installed — Settings → Tools → "
                           "Ultimate ASI Loader.")


class OptiPanesCombo(NAGOComboBox):
    """NAGOComboBox whose popup is the two-pane DLL / ASI picker."""
    proton_names = None     # tuple: only these names pickable (Proton's copy)
    def showPopup(self):
        old = self._live_popup()
        if old is not None:
            old.hide()
            old.deleteLater()
        self._popup = _OptiPanesPopup(self)
        self._popup.item_selected.connect(self._on_item_selected)
        self._set_open(True)
        self._popup.showUnder(self)


# ── Proton Selector Widget ─────────────────────────────────────────────────────
class ProtonComboBox(QWidget):
    """
    A combo box that lists auto-detected Proton installations, ending with
    'Custom path…'. Choosing that opens a file picker straight away; the
    picked build becomes an ordinary entry in the list ("<name> · custom")
    and the closed box shows its full path on hover. There is no separate
    path field (there used to be: a text box + Browse under the combo, or
    beside it in Settings — two controls for one choice).

    horizontal=False (default): combo row, hint label underneath.
    horizontal=True: one row, combo + rescan + extra buttons.

    Accepts optional extra_buttons (list of QPushButton) appended to the
    combo row (used by game dialog for Winecfg / Winetricks).

    show_wine (default False): also list "System Wine" as a selectable
    option. Callers pass True only for Tool rows. Never offered for games.
    """
    size_changed = pyqtSignal()  # fired when the visible content area shrinks/grows

    def __init__(self, current_path: str = "", extra_buttons: list = None,
                 horizontal: bool = False, config: dict = None,
                 compact_rescan: bool = False, show_wine: bool = False,
                 stacked: bool = False, parent=None):
        super().__init__(parent)
        # stacked (Edit dialog): combo full width, the extra buttons on their
        # own row underneath WITH labels, custom path full width with Browse
        # and the found-count below it. No Rescan — the list is rescanned
        # every time the dialog opens, which is when a new build shows up.
        self._stacked       = bool(stacked) and not horizontal
        self._installs      = find_proton_installations()
        self._system_wine   = find_system_wine() if show_wine else None
        self._show_wine_requested = show_wine
        self._extra_buttons = extra_buttons or []
        self._horizontal    = horizontal
        self._config        = config  # used by _browse() to remember the last folder browsed
        # compact_rescan: in the game/tool Add flow the prefix-tool icon cluster
        # (Winecfg/Winetricks/Run-in-Prefix) is hidden, leaving Rescan alone next
        # to the combo. A lone 36x36 icon reads as unfinished there, so render it
        # as a plain text "Rescan" button (auto-sized like Browse). In Edit the
        # cluster is still present, so the icon form is kept — pixel-identical to
        # before. Vertical layout only; horizontal (settings) already labels it.
        self._compact_rescan = compact_rescan
        self._build(current_path)

    def _build(self, current_path: str):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # ── Shared: combo box ─────────────────────────────────────────────────
        self.combo = ProtonPanesCombo()     # two-pane popup (families | builds)
        self.combo.setObjectName("dlgCombo")
        self._fill_combo(self._installs)

        # No Rescan button: the list re-reads the installed builds every time
        # it opens (_refresh_installs; the scan is cached against the Proton
        # folders' state on disk, so an unchanged list costs nothing). A build
        # installed while NAGO is open shows up the next time you open it.
        self.combo.before_popup = self._refresh_installs

        # Custom build: picked from the list itself (see _pick_custom).
        self._custom_path = ""   # the custom entry's value, "" when none
        self._prev_data = None   # last real selection, restored on Cancel
        self._picking = False

        if self._horizontal:
            self.combo.setFixedWidth(280)
            main_row = QHBoxLayout()
            main_row.setContentsMargins(0, 0, 0, 0)
            main_row.setSpacing(8)

            # Left half: combo + extra buttons
            left = QHBoxLayout()
            left.setContentsMargins(0, 0, 0, 0)
            left.setSpacing(6)
            left.addWidget(self.combo)
            for btn in self._extra_buttons:
                left.addWidget(btn)

            main_row.addLayout(left, 0)
            main_row.addStretch(1)
            layout.addLayout(main_row)

        elif self._stacked:
            layout.setSpacing(12)
            layout.addWidget(self.combo)
            if self._extra_buttons:
                _btn_row = QHBoxLayout()
                _btn_row.setContentsMargins(0, 0, 0, 0)
                _btn_row.setSpacing(8)
                for btn in self._extra_buttons:
                    _btn_row.addWidget(btn, 1)
                layout.addLayout(_btn_row)
        else:
            # ── Vertical layout (original, game dialog) ───────────────────────
            combo_row = QHBoxLayout()
            combo_row.setContentsMargins(0, 0, 0, 0)
            combo_row.setSpacing(6)
            combo_row.addWidget(self.combo, 1)
            for btn in self._extra_buttons:
                combo_row.addWidget(btn)
            layout.addLayout(combo_row)

        # ── Hint label (vertical mode only — horizontal mode uses a pill in the card header) ──
        count = len(self._installs)
        self.combo.found_text = self._stacked_count_text(count)
        if self._stacked:
            self.hint_lbl = None   # the count is at the bottom of the dropdown
        elif not self._horizontal:
            self.hint_lbl = QLabel(
                f"Found {count} Proton installation{'s' if count != 1 else ''}." if count
                else "No Proton installations detected. Install Proton via Steam or pick Custom path…"
            )
            self.hint_lbl.setObjectName("coverHintLbl")
            layout.addWidget(self.hint_lbl)
        else:
            self.hint_lbl = None   # not shown; settings card owns the pill

        self.combo.currentIndexChanged.connect(self._on_combo_change)
        self._set_current(current_path)

    @staticmethod
    def _stacked_count_text(count: int) -> str:
        if not count:
            return "No Proton builds found"
        return f"{count} Proton build{'s' if count != 1 else ''} found"

    def _fill_combo(self, installs: list):
        """Populate self.combo from an installs list. Always ends with separator + Custom."""
        # Auto-managed options first — let umu resolve/download Proton instead of pinning
        # a path. UMU_DEFAULT_SENTINEL ("__umu_default__") means "set no PROTONPATH",
        # which umu treats as its UMU-Proton stable default (auto-downloaded if absent).
        # GE-Proton is umu's only real codename; it auto-fetches the latest GE build.
        # The sentinel is a distinct non-empty value on purpose: empty string is already
        # overloaded in the launch path's `or` fallthrough as "nothing selected → default",
        # so a literal "" here would let a game pinned to UMU-Proton fall through to the
        # global default. A truthy sentinel survives the `or` and is honoured.
        self._add_two_col("UMU-Proton", "auto · stable", UMU_DEFAULT_SENTINEL)
        self._add_two_col("GE-Proton", "auto · latest", "GE-Proton")
        if self._system_wine is not None:
            self.combo.addItem(self._system_wine["label"], userData=SYSTEM_WINE_SENTINEL)
        elif self._show_wine_requested:
            self.combo.addItem("System Wine — not found", userData=SYSTEM_WINE_SENTINEL)
            self.combo.model().item(self.combo.count() - 1).setEnabled(False)
        self.combo.insertSeparator(self.combo.count())
        if installs:
            # Grouped by family (GE, Valve, CachyOS, Wineland, UMU, other),
            # newest first inside each. The installs list itself stays
            # newest-first for everything else that reads it.
            for inst, tgt in sorted(_merge_latest_links(installs),
                                    key=lambda p: (p[0].get("fam", 5), -p[0]["ts"],
                                                   p[0]["label"].lower())):
                src = tgt or inst          # merged: the build's own name ("11-16")
                det = inst.get("detail", "")              # carries the green "Latest" pill
                if tgt is not None and "latest" not in det.lower():
                    det = f"latest · {det}" if det else "latest"
                self._add_two_col(src.get("name") or src["label"], det, inst["path"],
                                  fam=inst.get("fam", 5))
                if tgt is not None:
                    self.combo.setItemData(self.combo.count() - 1,
                                           (inst["path"], tgt["path"]), _COMBO_PAIR_ROLE)
        else:
            self.combo.addItem("No Proton found — pick Custom path…", userData="")
        self.combo.insertSeparator(self.combo.count())
        self.combo.addItem("Custom path…", userData="__custom__")
        self.combo.setItemDelegate(ComboSeparatorDelegate(self.combo))

    def _add_two_col(self, name: str, detail: str, data, fam=None,
                     warn: bool = False, index: int = -1):
        """Add (or insert at `index`) a name + muted-detail row."""
        text = f"{name}{_COMBO_SEP}{detail}" if detail else name
        if index < 0:
            self.combo.addItem(text, userData=data)
            index = self.combo.count() - 1
        else:
            self.combo.insertItem(index, text, userData=data)
        if detail:
            self.combo.setItemData(index, detail, _COMBO_DETAIL_ROLE)
        if warn:
            self.combo.setItemData(index, True, _COMBO_DETAIL_WARN_ROLE)
        if fam is not None:
            self.combo.setItemData(index, fam, _COMBO_FAM_ROLE)

    def _set_current(self, path: str):
        if not path:
            # No saved Proton → select the "GE-Proton (auto · latest)" item, because an
            # empty/legacy value floors to GE-Proton at launch. Selecting index 0
            # (UMU-Proton) instead would make the UI claim UMU while launch used GE — a
            # display/behaviour mismatch. Find GE-Proton by userData rather than a magic
            # index so it survives reordering.
            idx = 0
            for i in range(self.combo.count()):
                if self.combo.itemData(i) == "GE-Proton":
                    idx = i
                    break
            if self.combo.count() > 0:
                self.combo.setCurrentIndex(idx)
        else:
            matched = False
            idx = self._index_for_path(path)
            if idx >= 0 and self.combo.itemData(idx) != path:
                # A game pinned to the build itself (11-16, not the Latest
                # link) lands on the merged row: the row takes the game's own
                # path, so saving never swaps the pin for the link.
                _pair = self.combo.itemData(idx, _COMBO_PAIR_ROLE)
                if _pair and path in _pair:
                    self.combo.setItemData(idx, path)
            if idx < 0 and _proton_value_is_missing(path):
                # Pinned build deleted since it was picked: show it by name
                # instead of quietly turning it into a Custom path. Kept as
                # the selection — launch falls back (resolve_proton_value)
                # until the user picks something else.
                _mn, _md, _mf = _proton_pretty(_proton_missing_label(path))
                idx = self._first_install_index()
                for _i in range(self.combo.count()):
                    _f = self.combo.itemData(_i, _COMBO_FAM_ROLE)
                    if _f is not None and _f <= _mf:
                        idx = _i + 1
                self._add_two_col(_mn, f"{_md} · missing" if _md else "missing",
                                  path, fam=_mf, warn=True, index=idx)
            if idx >= 0:
                self.combo.setCurrentIndex(idx)
                matched = True
            if not matched:
                self._select_custom(path)
        _d = self.combo.currentData()
        if _d != "__custom__":
            self._prev_data = _d
        self._sync_path_tip()

    def _index_for_path(self, path: str) -> int:
        """Combo index holding `path`: an exact match first, then any listed
        build that is the same folder on disk. The second covers selections
        saved before build folders kept their symlinks (a 'Latest' link was
        stored as its target), and other spellings of the same folder. -1
        when nothing matches."""
        for i in range(self.combo.count()):
            if self.combo.itemData(i) == path:
                return i
        if not (path.startswith("/") or path.startswith("~")):
            return -1
        try:
            want = Path(path).expanduser().resolve()
        except OSError:
            return -1
        if not want.exists():
            return -1
        for i in range(self.combo.count()):
            d = self.combo.itemData(i)
            if isinstance(d, str) and d.startswith("/"):
                try:
                    if Path(d).resolve() == want:
                        return i
                except OSError:
                    pass
        return -1

    def _first_install_index(self) -> int:
        """Index just after the separator that ends the auto options — where
        the installed builds start."""
        for i in range(self.combo.count()):
            if self.combo.itemData(i) is None:
                return i + 1
        return 0

    def _on_combo_change(self, idx):
        data = self.combo.itemData(idx)
        if data is None:
            self.combo.setCurrentIndex(idx + 1)
            return
        if data == "__custom__":
            # Deferred: the popup is still closing inside this signal, and a
            # modal dialog opened from here can come up under it.
            if not self._picking:
                self._picking = True
                QTimer.singleShot(0, self._pick_custom)
            return
        self._prev_data = data
        self._sync_path_tip()

    def _pick_custom(self):
        """'Custom path…' was chosen: pick the build, or put the previous
        selection back on Cancel."""
        # _picking stays set until the new selection is in place. Inserting
        # the custom entry (or removing the old one) moves 'Custom path…' to
        # a new index while it is still the current item; Qt reports that as
        # a selection change, which used to open the picker a second time.
        try:
            path = self._browse()
            if path:
                self._select_custom(path)
                return
            idx = self.combo.findData(self._prev_data) if self._prev_data is not None else -1
            if idx < 0:
                idx = self.combo.findData("GE-Proton")
            self.combo.setCurrentIndex(max(idx, 0))
        finally:
            self._picking = False

    def _select_custom(self, path: str):
        """Select `path`, adding it as the list's one custom entry when it is
        not a build already listed (picking a listed one just selects it)."""
        path = (path or "").strip()
        if not path:
            return
        idx = self._index_for_path(path)
        if idx < 0:
            if self._custom_path:
                _old = self.combo.findData(self._custom_path)
                if _old >= 0:
                    self.combo.removeItem(_old)
            _nm, _dt, _ = _proton_pretty(_proton_missing_label(path))
            # Before the separator that precedes 'Custom path…' (last item).
            idx = max(self.combo.count() - 2, 0)
            self._add_two_col(_nm, f"{_dt} · custom" if _dt else "custom",
                              path, index=idx)
            self._custom_path = path
        self.combo.setCurrentIndex(idx)

    def _sync_path_tip(self):
        """Hovering the closed box shows the full path of a custom build —
        the name alone can't say where it lives."""
        _d = self.combo.currentData()
        self.combo.setToolTip(_d if (self._custom_path and _d == self._custom_path) else "")

    def _browse(self) -> str:
        # Returns the picked file, "" on Cancel.
        # Dedicated key, not the shared last_browse_dir — Proton installs
        # typically live in one consistent location separate from wherever
        # game exes/covers/installers were last browsed from, so sharing
        # the key would usually point this dialog somewhere unhelpful.
        #
        # Only persist the folder. Install workers can update config while
        # the file picker is open.
        # getOpenFileName, not getExistingDirectory — every other Browse
        # button in the app (exe, GOG exe, cover, Run in Prefix) uses the
        # file picker and all confirmed to remember their folder correctly
        # across a full app restart. The folder picker this used to use
        # apparently doesn't share that memory on KDE's native dialog —
        # folder-select and file-select are different native dialogs
        # under the hood, not just different arguments to the same one.
        # Selecting the proton binary directly is also strictly more
        # precise than the old approach, which picked a folder and then
        # guessed proton lived inside it.
        start_dir = browse_dir(key="last_proton_browse_dir")
        path, _ = QFileDialog.getOpenFileName(
            self.window(), "Select Proton Executable", start_dir
        )
        if not path:
            return ""
        remember_browse_dir(self._config, path, key="last_proton_browse_dir")
        return path

    def _refresh_installs(self):
        """Re-read the installed builds; rebuild the list only if they changed."""
        new = find_proton_installations()
        if [e.get("path") for e in new] != [e.get("path") for e in self._installs]:
            self._rebuild_list(new)

    def _rescan(self):
        _invalidate_proton_cache()
        self._rebuild_list(find_proton_installations())

    def _rebuild_list(self, installs):
        self._installs = installs
        current = self.selected_path()
        # Rebuild combo items (keep Custom at end). The custom entry goes with
        # the clear; _set_current below adds it back if it isn't now listed.
        self.combo.blockSignals(True)
        self.combo.clear()
        self._custom_path = ""
        self._fill_combo(self._installs)
        self.combo.blockSignals(False)
        count = len(self._installs)
        self.combo.found_text = self._stacked_count_text(count)
        if self.hint_lbl is not None and self._stacked:
            self.hint_lbl.setText(self._stacked_count_text(count))
        elif self.hint_lbl is not None:
            self.hint_lbl.setText(
                f"Found {count} Proton installation{'s' if count != 1 else ''}." if count
                else "No Proton installations detected."
            )
        self.size_changed.emit()
        self._set_current(current)

    def selected_path(self) -> str:
        data = self.combo.currentData()
        if data == "__custom__" or data is None:
            # Only while the picker is open — the previous choice still holds.
            return self._prev_data or ""
        return data or ""
