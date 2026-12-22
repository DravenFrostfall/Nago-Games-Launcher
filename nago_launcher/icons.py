"""Font loading (Inter, Phosphor) and icon rendering helpers, including the button spinner."""

import functools
import sys

from PyQt6.QtCore import QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel

from .assets import (
    _INTER_MED_TTF, _INTER_REG_TTF, _nago_asset, _PHOSPHOR_FILL_TTF, _PHOSPHOR_TTF,
    PH,
)
from .theme import _current_theme, _t, _T_SWAP


try:
    from PyQt6.QtSvg import QSvgRenderer
    _QSvgRenderer_available = True
except ImportError:
    _QSvgRenderer_available = False


_INTER_LOADED  = False        # set by _load_inter_font()
_PHOSPHOR_FONT_ID = -1        # QFontDatabase id, populated in _load_phosphor_font()
_PHOSPHOR_FILL_FONT_ID = -1   # QFontDatabase id for the Fill-weight star subset


def _load_phosphor_font():
    """Load the Phosphor TTFs into Qt's font database. Safe to call multiple times."""
    global _PHOSPHOR_FONT_ID, _PHOSPHOR_FILL_FONT_ID
    if QApplication.instance() is None:
        return                          # QApplication not yet created
    from PyQt6.QtGui import QFontDatabase
    if _PHOSPHOR_FONT_ID == -1 and _PHOSPHOR_TTF.exists():
        _PHOSPHOR_FONT_ID = QFontDatabase.addApplicationFont(str(_PHOSPHOR_TTF))
        if _PHOSPHOR_FONT_ID == -1:
            print(f"[NAGO] Warning: failed to load Phosphor font from {_PHOSPHOR_TTF}",
                  file=sys.stderr)
    # Fill-weight star subset — optional. If absent, filled stars degrade to
    # outline (rendered from the Regular family) rather than crashing.
    if _PHOSPHOR_FILL_FONT_ID == -1 and _PHOSPHOR_FILL_TTF.exists():
        _PHOSPHOR_FILL_FONT_ID = QFontDatabase.addApplicationFont(str(_PHOSPHOR_FILL_TTF))
        if _PHOSPHOR_FILL_FONT_ID == -1:
            print(f"[NAGO] Warning: failed to load Phosphor Fill font from {_PHOSPHOR_FILL_TTF}",
                  file=sys.stderr)


def _load_inter_font():
    """Register the bundled Inter TTFs (UI font). Safe to call multiple times.
    If the files are missing, silently falls back to the QSS stack's
    'Noto Sans' — the app still runs, just renders with the system sans."""
    global _INTER_LOADED
    if _INTER_LOADED or QApplication.instance() is None:
        return
    from PyQt6.QtGui import QFontDatabase
    ok = False
    for ttf in (_INTER_REG_TTF, _INTER_MED_TTF):
        if ttf.exists():
            if QFontDatabase.addApplicationFont(str(ttf)) != -1:
                ok = True
            else:
                print(f"[NAGO] Warning: failed to load Inter font from {ttf}",
                      file=sys.stderr)
    if ok:
        _INTER_LOADED = True
        # Painted text (QPainter with self.font()/QFont()) reads the app
        # default font, not QSS — retarget its family, preserving size.
        app = QApplication.instance()
        f = app.font()
        f.setFamily("Inter")
        app.setFont(f)


def _ph_family() -> str:
    """Return the loaded Phosphor font family name, or empty string."""
    from PyQt6.QtGui import QFontDatabase
    if _PHOSPHOR_FONT_ID != -1:
        families = QFontDatabase.applicationFontFamilies(_PHOSPHOR_FONT_ID)
        if families:
            return families[0]
    return ""


def _ph_fill_family() -> str:
    """Return the loaded Phosphor Fill (star subset) family name, or empty string."""
    from PyQt6.QtGui import QFontDatabase
    if _PHOSPHOR_FILL_FONT_ID != -1:
        families = QFontDatabase.applicationFontFamilies(_PHOSPHOR_FILL_FONT_ID)
        if families:
            return families[0]
    return ""


# Default icon colors, resolved per-theme at call time. Icons bake their color
# into a pixmap at construction, so a live theme switch leaves them stale until
# the app restarts — accepted: theme changes go through Save Settings and land
# fully on next launch.
_ICON_DEFAULT_DARK  = "#c8c8d0"   # lighter than body-muted text, short of white
_ICON_DEFAULT_LIGHT = "#52525b"   # dark gray — light theme needs darker, not lighter

def ph_icon(name: str, size: int = 16, color: str | None = None) -> QIcon:
    """
    Render a Phosphor icon glyph into a QIcon.
    color=None resolves the theme-appropriate default at call time — this
    wrapper stays uncached so the resolved color (not None) forms the cache
    key; otherwise the first theme to render would poison the cache.
    """
    _req_color = color
    if color is None:
        color = (_ICON_DEFAULT_DARK if _current_theme() == "dark"
                 else _ICON_DEFAULT_LIGHT)
    # Device pixel ratio: the highest of all connected screens (Qt's
    # QGuiApplication.devicePixelRatio). Part of the cache key, so a scaled
    # display gets glyphs drawn at its real resolution instead of a
    # size-px bitmap stretched up and blurred.
    _app = QApplication.instance()
    dpr = round(float(_app.devicePixelRatio()), 2) if _app else 1.0
    icon = _ph_icon_render(name, size, color, max(1.0, dpr))
    # Remember how this icon was asked for, keyed by the icon itself, so a
    # live theme switch can redraw it (None = "the theme's default colour").
    _PH_SPECS[icon.cacheKey()] = (name, size, _req_color)
    return icon


_PH_SPECS: dict[int, tuple] = {}


def refresh_ph_icons(old_theme: str) -> int:
    """Redraw every Phosphor icon on a live widget for the theme just
    switched to. Icons asked for with no colour take the new default;
    icons drawn with a _t() colour take that pair's other half; explicit
    literals (white on accent buttons, accent tints) are left alone.
    Returns how many were redrawn."""
    swap = _T_SWAP.get(old_theme, {})

    def _new(icon: QIcon):
        spec = _PH_SPECS.get(icon.cacheKey()) if not icon.isNull() else None
        if not spec:
            return None
        name, size, col = spec
        if col is not None:
            if col.lower() in ("#ffffff", "#fff", "#000000", "#000"):
                return None          # white-on-accent etc. — never themed
            pair = swap.get(col.lower())
            if pair is None:
                return None          # theme-independent colour: keep as is
            col = _t(*pair)
        return ph_icon(name, size, col)

    n = 0
    for w in QApplication.allWidgets():
        if isinstance(w, QAbstractButton):
            ic = _new(w.icon())
            if ic is not None:
                w.setIcon(ic)
                n += 1
        for a in w.actions():
            ic = _new(a.icon())
            if ic is not None:
                a.setIcon(ic)
                n += 1
        if hasattr(w, "_repaint_icon"):       # _SegTab and friends own theirs
            try:
                w._repaint_icon()
            except Exception:
                pass
    return n


# Icons added after the font was first bundled, with a stand-in that every
# copy has: an older or cut-down Phosphor file in assets/ draws the stand-in
# instead of a blank.
_PH_FALLBACK = {
    "caret-down": "caret-right",
    "dots-three": "dots-three-vertical",
    "toolbox":    "wrench",
    "rocket-launch": "play",
    "wine":          "wrench",
    "hexagon":       "app-window",
    "shooting-star": "star",
}


@functools.lru_cache(maxsize=256)
def _ph_icon_render(name: str, size: int, color: str, dpr: float = 1.0) -> QIcon:
    """
    Render a Phosphor icon glyph into a QIcon by painting it onto a QPixmap.
    Lazy-loads the font on first call so call order doesn't matter.
    Result is cached — same name/size/color returns the same QIcon instance.
    """
    _load_phosphor_font()          # no-op if already loaded
    family = _ph_family()
    target = max(1, round(size * dpr))     # device pixels actually shown
    canvas = target * 3            # render at 3x for crisp edges, scale down
    px = QPixmap(canvas, canvas)
    px.fill(Qt.GlobalColor.transparent)
    if not family:
        return QIcon(px)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    font = QFont(family)
    font.setPixelSize(canvas)
    cp = PH.get(name, 0x0020)
    if name in _PH_FALLBACK and not QFontMetrics(font).inFontUcs4(cp):
        cp = PH.get(_PH_FALLBACK[name], cp)
    painter.setFont(font)
    painter.setPen(QColor(color))
    painter.drawText(QRect(0, 0, canvas, canvas),
                     Qt.AlignmentFlag.AlignCenter,
                     chr(cp))
    painter.end()
    px = px.scaled(target, target,
                   Qt.AspectRatioMode.KeepAspectRatio,
                   Qt.TransformationMode.SmoothTransformation)
    px.setDevicePixelRatio(dpr)
    icon = QIcon(px)
    # Render a dimmer copy of the glyph and register it as the Disabled-mode
    # pixmap. These are icon-only buttons (no text), so QSS `color` can't reach
    # them — Qt's auto-generated disabled icon is too faint on a dark surface.
    # Giving QIcon an explicit Disabled pixmap makes Qt swap to it automatically
    # whenever the button is disabled, with no per-button code.
    dim = QPixmap(canvas, canvas)
    dim.fill(Qt.GlobalColor.transparent)
    dpainter = QPainter(dim)
    dpainter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    dpainter.setRenderHint(QPainter.RenderHint.Antialiasing)
    dpainter.setFont(font)
    dim_color = QColor(color)
    dim_color.setAlpha(70)         # ~27% opacity — clearly reads as "off"
    dpainter.setPen(dim_color)
    dpainter.drawText(QRect(0, 0, canvas, canvas),
                      Qt.AlignmentFlag.AlignCenter,
                      chr(cp))
    dpainter.end()
    dim = dim.scaled(target, target,
                     Qt.AspectRatioMode.KeepAspectRatio,
                     Qt.TransformationMode.SmoothTransformation)
    dim.setDevicePixelRatio(dpr)
    icon.addPixmap(dim, QIcon.Mode.Disabled)
    return icon


def ph_label(name: str, size: int = 16, color: str | None = None) -> QLabel:
    """
    Return a QLabel showing a single Phosphor icon glyph as a pixmap.
    Safe against stylesheet font-family overrides.
    ph_icon() is cached so the pixmap is only rendered once per name/size/color.
    """
    lbl = QLabel()
    lbl.setPixmap(ph_icon(name, size, color).pixmap(size, size))
    lbl.setFixedSize(size + 4, size + 4)
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setObjectName("phIcon")
    return lbl


def store_icon(name: str, size: int = 16, color: str = "#ffffff") -> QIcon:
    """See _store_icon_render. Adds the screen's pixel ratio to the cache key
    (as ph_icon does), so a scaled display gets a sharp icon, not one drawn
    at 1x and stretched."""
    _app = QApplication.instance()
    dpr = round(float(_app.devicePixelRatio()), 2) if _app else 1.0
    return _store_icon_render(name, size, color, max(1.0, dpr))


@functools.lru_cache(maxsize=32)
def _store_icon_render(name: str, size: int, color: str, dpr: float = 1.0) -> QIcon:
    """
    Load a store SVG icon from the NAGO icons directory and render it as a
    monochrome QIcon at the requested size and color.

    `name` is the SVG filename without extension, e.g. "steam", "lutris".
    Falls back to an empty QIcon silently if the file is missing or
    PyQt6.QtSvg is unavailable — the button still shows its text label.

    Color is applied by painting the SVG path onto a solid-color mask so
    all pixels become the requested color regardless of the SVG's own fill.
    This matches how ph_icon() works — theme-driven monochrome rendering.
    """
    if not _QSvgRenderer_available:
        return QIcon()
    svg_path = _nago_asset("assets", "icons", f"{name}.svg")
    if not svg_path.is_file():
        return QIcon()
    try:
        renderer = QSvgRenderer(str(svg_path))
        target = max(1, round(size * dpr))   # device pixels actually shown
        canvas = target * 3  # render at 3x for crisp edges, scale down
        # Preserve the SVG's own aspect ratio — render into a centered
        # square region so non-square viewBoxes don't skew.
        vp = renderer.viewBoxF()
        if vp.width() > 0 and vp.height() > 0:
            aspect = vp.width() / vp.height()
        else:
            aspect = 1.0
        if aspect >= 1.0:
            rw = float(canvas)
            rh = canvas / aspect
        else:
            rw = canvas * aspect
            rh = float(canvas)
        rx = (canvas - rw) / 2.0
        ry = (canvas - rh) / 2.0
        # Render SVG into a pixmap with transparency
        raw = QPixmap(canvas, canvas)
        raw.fill(Qt.GlobalColor.transparent)
        painter = QPainter(raw)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(rx, ry, rw, rh))
        painter.end()
        # Convert to monochrome: use the SVG alpha channel as a mask,
        # paint every opaque pixel in the requested color.
        result = QPixmap(canvas, canvas)
        result.fill(Qt.GlobalColor.transparent)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(0, 0, raw)
        painter.setCompositionMode(
            QPainter.CompositionMode.CompositionMode_SourceIn
        )
        painter.fillRect(result.rect(), QColor(color))
        painter.end()
        result = result.scaled(
            target, target,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        result.setDevicePixelRatio(dpr)
        return QIcon(result)
    except Exception:
        return QIcon()


@functools.lru_cache(maxsize=64)
def _spinner_icon(angle: int, size: int = 22, color: str = "#c8c8d0") -> QIcon:
    """Render the circle-notch glyph rotated by `angle` degrees.
    Cached per (angle, size, color) — only 12 distinct angles at 30° steps,
    so the cache stays tiny and each frame is rendered at most once."""
    _load_phosphor_font()
    family = _ph_family()
    canvas = size * 3
    px = QPixmap(canvas, canvas)
    px.fill(Qt.GlobalColor.transparent)
    if family:
        painter = QPainter(px)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(canvas / 2, canvas / 2)
        painter.rotate(angle)
        painter.translate(-canvas / 2, -canvas / 2)
        font = QFont(family)
        font.setPixelSize(canvas)
        painter.setFont(font)
        painter.setPen(QColor(color))
        painter.drawText(QRect(0, 0, canvas, canvas),
                         Qt.AlignmentFlag.AlignCenter,
                         chr(PH["circle-notch"]))
        painter.end()
    px = px.scaled(size, size,
                   Qt.AspectRatioMode.KeepAspectRatio,
                   Qt.TransformationMode.SmoothTransformation)
    return QIcon(px)


class _ButtonSpinner:
    """Animates a rotating circle-notch icon on a QPushButton while a task runs.
    Restores the button's original icon when stopped. Safe to start/stop repeatedly.

    Usage:
        spin = _ButtonSpinner(my_button)
        spin.start()          # button shows a real spinning icon
        ... background work ...
        spin.stop()           # original icon restored
    """
    def __init__(self, button, size: int = 22, color: str | None = None):
        self._btn   = button
        self._size  = size
        # Resolve the theme default here (uncached) — _spinner_icon is
        # lru_cached, so it must always receive a concrete color.
        if color is None:
            color = (_ICON_DEFAULT_DARK if _current_theme() == "dark"
                     else _ICON_DEFAULT_LIGHT)
        self._color = color
        self._angle = 0
        self._orig_icon = None
        self._timer = QTimer(button)
        self._timer.setInterval(80)   # ~12.5 fps — smooth enough, cheap
        self._timer.timeout.connect(self._tick)

    def start(self):
        if self._timer.isActive():
            return
        self._orig_icon = self._btn.icon()
        self._angle = 0
        self._timer.start()
        self._tick()

    def _tick(self):
        self._angle = (self._angle + 30) % 360
        try:
            self._btn.setIcon(_spinner_icon(self._angle, self._size, self._color))
        except RuntimeError:
            self._timer.stop()   # button was destroyed mid-spin

    def stop(self):
        self._timer.stop()
        if self._orig_icon is not None:
            try:
                self._btn.setIcon(self._orig_icon)
            except RuntimeError:
                pass
            self._orig_icon = None


# ── umu-launcher integration ───────────────────────────────────────────────────
# Extensions that mean "this is a Windows binary and needs Proton". Allowlist,
# not a denylist: anything NOT in here is treated as native, which is the only
# way to cover extensionless Linux ELF binaries (the common case — OpenNox and
# most GOG Linux builds ship a bare executable with no suffix at all).
#
# Used to stop a store breadcrumb from deciding the runtime. A GOG Linux build
# sits next to the same goggame-<id>.info as a Windows one, so the breadcrumb
# answers "which store", never "which runtime". Before this, any executable
# with that file as a sibling was classed "gog" — which _is_proton_runtime
# treats as Proton — so a native binary was handed to umu and failed, while the
# runner pill still displayed "Native" (the type flip runs with signals
# blocked). See _scan_exe_for_store.
WINDOWS_EXE_EXTS = {".exe", ".lnk", ".bat", ".cmd", ".com", ".msi"}
