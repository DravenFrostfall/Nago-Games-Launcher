"""Colours and theming: dark/light tokens, accent colours, stylesheet loading, card sizes and drop shadows."""

import functools
import gc
import re

from PyQt6.QtCore import QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPalette, QPen, QPixmap
from PyQt6.QtWidgets import QApplication

from .config import CARD_WIDTH_MAX, CARD_WIDTH_MIN, DEFAULTS, get_setting
from .assets import _nago_asset
from .common import MIN_TEXT_PX


# Saved theme names drawn by the light branches. The rest are dark.
LIGHT_THEMES = ("light", "paper")


def _current_theme() -> str:
    """Return 'light' or 'dark' from the running app's nagoTheme property.
    Safe to call from paintEvent — never raises."""
    app = QApplication.instance()
    if app is None:
        return "dark"
    return (app.property("nagoTheme") or "dark")


# Midnight. Group original greys by their display
# colour so QSS, inline styles and custom painters share a single palette.
# Accents, status colours and artwork keep their own colours.
_MIDNIGHT_GROUPS = {
    "#121419": ("#18181b", "#19191c"),
    "#1c1f25": ("#222227", "#1f1f24", "#26262b"),
    "#22262d": ("#242429", "#2a2a30", "#2c2c32"),
    "#0f1115": ("#171718", "#1b1b1c", "#141417", "#111114"),
    "#3b424a": ("#3d3d43", "#333338", "#3a3a42", "#45454e", "#3d3d42"),
    "#3b424b": ("#2d2d32", "#3a3a40", "#3a3a43"),
    "#48505b": ("#353539", "#424248", "#444448", "#32323a"),
    "#f4f6f8": ("#f4f4f5", "#e4e4e7"),
    "#bbc0c7": ("#a1a1aa", "#adaeb8", "#c4c4cf"),
    "#9ba2ab": ("#7e7e88", "#909098", "#38383e", "#45454d"),
}


_MIDNIGHT = {source: color for color, sources in _MIDNIGHT_GROUPS.items()
             for source in sources}
_active_dark = "dark"
_active_light = "light"


# ── Dark-theme blue tint ────────────────────────────────────────────────────
# Every dark-theme surface/border grey is re-hued towards blue at the same
# lightness, so the whole dark UI shifts together instead of colour by colour.
# Applied in ONE place per route: DARK_TOKENS (QSS), _t() (inline styles),
# _apply_palette (QPalette), and the painters' dark-branch literals.
#   _DARK_TINT_SAT        — how much blue: 0 = the old neutral greys.
#   _DARK_TINT_HUE        — hue for the darkest greys (backgrounds).
#   _DARK_TINT_HUE_LIGHT  — hue the lighter greys (island, buttons, borders)
#                           slide to. Any hue below 240° puts part of the tint
#                           into GREEN (220° → a third of it); invisible on the
#                           near-black backgrounds, but on lighter greys that
#                           green step shows and reads teal. Ramping towards
#                           pure blue as lightness rises keeps the backgrounds
#                           exactly as tuned and stops the lighter ones drifting
#                           green. Set equal to _DARK_TINT_HUE to disable.
# Only near-neutral, dark colours are touched (channel spread ≤ 14 and
# lightness ≤ 0.42): text greys, accents, status colours and every light-
# theme value pass through unchanged.
_DARK_TINT_SAT = 0.08
_DARK_TINT_HUE = 220.0
_DARK_TINT_HUE_LIGHT = 228.0
# Per-colour strength overrides, keyed by the ORIGINAL (untinted) grey.
# #222227 = sidebar and Settings sections: a touch more blue
# than everything else (0.10 → #212328 instead of #222327 at 0.08).
_DARK_TINT_SAT_OVERRIDE = {"#222227": 0.10}


@functools.lru_cache(maxsize=512)
def _stock_tint(color: str) -> str:
    if not _DARK_TINT_SAT or not isinstance(color, str):
        return color
    c = color.strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", c):
        return color
    r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
    if max(r, g, b) - min(r, g, b) > 14:
        return color
    L = (max(r, g, b) + min(r, g, b)) / 510.0
    if L > 0.42:
        return color
    _sat = _DARK_TINT_SAT_OVERRIDE.get(c.lower(), _DARK_TINT_SAT)
    # Tint strength grows with lightness in HSL, so the lighter greys
    # (island, buttons, borders) came out visibly bluer than the cards.
    # Cap it at what the cards (#222227, L≈0.143) get: every grey from the
    # cards up carries the SAME amount of blue, darker ones a little less.
    C = min((1 - abs(2 * L - 1)) * _sat,
            (1 - abs(2 * 0.143 - 1)) * _sat)
    # Hue ramps from _DARK_TINT_HUE (L ≤ 0.12, backgrounds) to
    # _DARK_TINT_HUE_LIGHT (L ≥ 0.20, island / buttons / borders).
    _f = min(1.0, max(0.0, (L - 0.12) / 0.08))
    h = ((_DARK_TINT_HUE + (_DARK_TINT_HUE_LIGHT - _DARK_TINT_HUE) * _f) / 60.0) % 6
    X = C * (1 - abs(h % 2 - 1))
    rgb = [(C, X, 0), (X, C, 0), (0, C, X), (0, X, C), (X, 0, C), (C, 0, X)][int(h)]
    m = L - C / 2
    return "#" + "".join(f"{max(0, min(255, round((v + m) * 255))):02x}" for v in rgb)


def _tint(color: str) -> str:
    if _active_dark == "midnight" and isinstance(color, str):
        override = _MIDNIGHT.get(color.lower())
        if override:
            return override
    return _stock_tint(color)


# ── Paper: warm version of the light theme ──────────────────────────────────
# Works like an image editor's gradient map: each light-theme grey is looked
# up by brightness, so a new light colour gets a matching warm one by itself.
# (grey level, warm colour), dark to light. The text end is darker than in
# Light, which keeps the dimmest text readable on the tan sidebar.
_PAPER_RAMP = (
    (24,  "#211b14"), (63,  "#41382c"), (84,  "#524738"), (116, "#625543"),
    (164, "#6f614c"), (179, "#b3a48a"), (200, "#cbbda4"), (210, "#d5c8b1"),
    (222, "#e8dfcd"), (237, "#efe7d8"), (241, "#f4ede0"), (250, "#f9f4ea"),
    (255, "#fffcf5"),
)


@functools.lru_cache(maxsize=512)
def _paper_tint(color: str) -> str:
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        return color
    rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    # Leave real colours alone, and warm greys too: every ramp colour has less
    # blue than red, so a value that already went through here stays put.
    if max(rgb) - min(rgb) > 14 or rgb[2] < rgb[0]:
        return color
    level = max(_PAPER_RAMP[0][0], sum(rgb) / 3)
    for (lo, a), (hi, b) in zip(_PAPER_RAMP, _PAPER_RAMP[1:]):
        if level <= hi:
            f = (level - lo) / (hi - lo)
            return "#" + "".join(
                f"{round(int(a[i:i + 2], 16) * (1 - f) + int(b[i:i + 2], 16) * f):02x}"
                for i in (1, 3, 5))
    return color


def _light_tint(color: str) -> str:
    """A light-theme colour as the active light palette shows it. Painters
    wrap their light literals in this, like _tint for the dark ones."""
    return _paper_tint(color) if _active_light == "paper" else color


def _contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colours."""
    def lum(color):
        v = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@functools.lru_cache(maxsize=64)
def _darken_until_readable(accent: str, background: str) -> str:
    """The accent, darkened only as far as text on this background needs."""
    c = QColor(accent)
    while _contrast(c.name(), background) < 4.5:
        c = c.darker(106)
    return c.name()


def _accent_text(accent: str) -> str:
    """An accent used as text: darker on Light and Paper, whose darkest
    surface is the sidebar, and the lighter variant on the dark themes."""
    if _current_theme() == "light":
        return _darken_until_readable(accent, LIGHT_TOKENS["__T_SIDEBAR_BG__"])
    return ACCENT_COLORS.get(accent, DEFAULT_ACCENT2)


def _on_accent(accent: str) -> str:
    """Text and icons on top of an accent fill (Save): white, but near-black
    on yellow and sky, where white is under 3:1."""
    return "#ffffff" if _contrast("#ffffff", accent) >= 3 else "#18181b"


def _t(dark: str, light: str) -> str:
    """Return dark or light inline style value based on current theme.
    Use for setStyleSheet() calls that can't be expressed as QSS object names.
    The dark value gets the theme's blue tint (see _tint), the light value
    Paper's warmth (see _light_tint)."""
    return _light_tint(light) if _current_theme() == "light" else _tint(dark)


# ── Stylesheet ─────────────────────────────────────────────────────────────────
# Palette — midpoint between original (#0d0d0f base) and lifted (#26262a base):
#   bg       #18181b  sidebar  #222227  surface  #2d2d32
#   surface2 #3d3d42  border   #424248  border2  #505058
#   text     #f4f4f5  text2    #a1a1aa  text3    #7e7e88
#   accent   #6366f1  accent2  #818cf8
# Fonts: all bumped +1px vs previous version


# Accent color palette — main color + lighter variant used for text/borders.
# Order matches the swatch order in SettingsPage.
ACCENT_COLORS = {
    "#4f46e5": "#818cf8",   # indigo   (default)
    "#dc2626": "#f87171",   # red
    "#ea580c": "#fb923c",   # orange
    "#eab308": "#fde047",   # yellow
    "#16a34a": "#4ade80",   # green
    "#0d9488": "#2dd4bf",   # teal
    "#0ea5e9": "#7dd3fc",   # sky
    "#2563eb": "#60a5fa",   # blue
    "#9333ea": "#c084fc",   # purple
    "#db2777": "#f472b6",   # pink
    "#92400e": "#d08a4e",   # brown
    "#475569": "#94a3b8",   # slate
}
DEFAULT_ACCENT  = DEFAULTS["accent_color"]
DEFAULT_ACCENT2 = "#818cf8"


# ── Theme token palettes ───────────────────────────────────────────────────────
# Every __T_*__ placeholder in nago-launcher.qss maps to one of these dicts.
# Token substitution happens in _apply_stylesheet BEFORE accent tokens so that
# a light-mode token value of "__ACCENT__" expands correctly in the second pass.
#
# Semantic groupings:
#   BG / SIDEBAR_BG / SURFACE / SURFACE2 / SURFACE_HOVER / TOPBAR_BG / DIALOG_BG /
#   SECTION_BG / CARD_BG / CARD_HOVER / ENV_HDR_BG — backgrounds
#   BORDER / BORDER2 / BORDER3 / BORDER_H — borders by weight/context
#   TEXT … TEXT8 / TEXT_DISABLED / PLACEHOLDER / MUTED / EMPTY — text
#   HOVER / HOVER2 / SEG_HOVER / WINBTN_PRESS / SURFACE_CHK — interactive states
#   SCROLLBAR / SEPARATOR / COMBO_BG / COMBO_BORDER / SEC_CHK_BORDER — misc
#   BTN_HOVER_OVERLAY — rgba overlay (white in dark, black in light)
#   LOG_BG / LOG_TEXT / LOG_BORDER / TOOLTIP_BG — log viewer & tooltip
DARK_CARD_BG = "#242429"  # Shared by QSS tiles and the hand-painted game cards.

DARK_TOKENS: dict[str, str] = {
    # Backgrounds
    "__T_NAME_SELECTION__":  "#3b5f8a",
    "__T_SELECTED_TEXT__":   "#818cf8",
    "__T_BG__":              "#18181b",
    "__T_SIDEBAR_BG__":      "#222227",
    "__T_SURFACE__":         "#2d2d32",
    "__T_SURFACE2__":        "#171718",
    "__T_BTN_BG__":          "#34343a",
    "__T_BTN_BORDER__":      "#46464d",
    "__T_PRIMARY_OFF_BG__":  "#2d2d32",
    "__T_PRIMARY_OFF_BORDER__": "#2d2d32",
    "__T_PANEL_BG__":        "#242429",   # Edit Game's cards
    "__T_SURFACE_HOVER__":   "#353539",
    "__T_SURFACE_CHK__":     "__ACCENT_BG__",  # expands in 2nd pass
    "__T_TOPBAR_BG__":       "#19191c",
    "__T_PRESS__":            "#141417",
    "__T_DIALOG_BG__":       "#18181b",
    "__T_SECTION_BG__":      "#222227",
    # Disabled fields sit one level above the card.
    "__T_INPUT_DIS_BG__":    "#2c2c32",
    "__T_DISABLED_BG__":     "#26262b",
    "__T_CARD_BG__":         DARK_CARD_BG,
    "__T_CARD_HOVER__":      "#32323a",
    "__T_COMBO_BG__":        "#141417",
    # Borders
    "__T_BORDER__":          "#3d3d43",
    "__T_BORDER2__":         "#333338",
    "__T_BORDER3__":         "#353539",
    "__T_BORDER_H__":        "#444448",
    "__T_BORDER_STRONG__":   "#505058",
    "__T_COMBO_BORDER__":    "#5a5a66",
    "__T_SEC_CHK_BORDER__":  "__ACCENT__",  # expands in 2nd pass — matches light theme
    # Text
    "__T_TEXT__":            "#f4f4f5",
    "__T_TEXT2__":           "#d4d4d8",
    "__T_TEXT3__":           "#a1a1aa",
    "__T_TEXT4__":           "#7e7e88",
    "__T_TEXT5__":           "#7e7e88",
    "__T_TEXT6__":           "#7e7e88",
    "__T_TEXT7__":           "#c4c4cf",
    "__T_TEXT8__":           "#909098",
    # Greyed out, but still readable (it used to be 1.5:1, which wasn't).
    "__T_TEXT_DISABLED__":   "#6a6a74",
    "__T_PILL_FG__":         "#4ade80",
    "__T_PILL_BG__":         "#274438",
    "__T_PILL_WARN_FG__":    "#fbbf24",
    "__T_PILL_WARN_BG__":    "#3b2e0a",
    "__T_PILL_ERR_FG__":     "#f87171",
    "__T_PILL_ERR_BG__":     "#3b1c1c",
    "__T_PILL_PEND_FG__":    "#7e7e88",
    "__T_PILL_PEND_BG__":    "#2d2d32",
    "__T_PLACEHOLDER__":     "#70707a",
    "__T_PLACEHOLDER_HI__":  "#7e7e88",   # search box: a little stronger
    "__T_EMPTY__":           "#7e7e88",
    # Interactive
    "__T_HOVER__":           "#424248",
    "__T_HOVER2__":          "#2d2d32",
    "__T_WINBTN_PRESS__":    "#2a2a2e",
    "__T_BTN_HOVER_OVERLAY__": "rgba(255,255,255,0.04)",
    # Misc
    "__T_SCROLLBAR__":       "#3a3a40",
    "__T_SEPARATOR__":       "#3a3a42",
    # Log & tooltip
    "__T_LOG_BG__":          "#111114",
    "__T_LOG_TEXT__":        "#c4c4cf",
    "__T_LOG_BORDER__":      "#333338",
    "__T_TOOLTIP_BG__":      "#2a2a30",
    # Danger button states
    "__T_DANGER_HOVER__":    "#3f1a1a",
    "__T_DANGER_PRESS__":    "#2a0f0f",
    "__T_ENVDEL_PRESS__":    "#1a0a0a",
    # New semantic tokens
    "__T_STAT_BG__":         "#1b1b1c",
    "__T_CAT_BADGE_FG__":    "#cbd5e1",
    "__T_CAT_BADGE_BG__":    "#1e293b",
}

_STOCK_TOKENS = {k: _stock_tint(v) for k, v in DARK_TOKENS.items()}
_MIDNIGHT_TOKENS = {k: _MIDNIGHT.get(v, _STOCK_TOKENS[k]) for k, v in DARK_TOKENS.items()}
_MIDNIGHT_TOKENS.update({
    "__T_NAME_SELECTION__": "__ACCENT__",
    "__T_SELECTED_TEXT__": "__ACCENT2__",
    # Soften dividers independently of the matching hover surface colours.
    "__T_BORDER3__": "#3c4450",
    "__T_SEPARATOR__": "#343b45",
    "__T_INPUT_DIS_BG__": _MIDNIGHT_TOKENS["__T_SURFACE2__"],
    "__T_BTN_BG__": _MIDNIGHT_TOKENS["__T_SURFACE__"],
    "__T_BTN_BORDER__": _MIDNIGHT_TOKENS["__T_BORDER2__"],
    "__T_TEXT_DISABLED__": "#777e88",
    "__T_PLACEHOLDER__": "#9ba2ab",
})
# Several modules import this dictionary directly. Preserve its identity.
DARK_TOKENS = _STOCK_TOKENS.copy()


LIGHT_TOKENS: dict[str, str] = {
    # Backgrounds
    "__T_NAME_SELECTION__":  "#3b5f8a",
    "__T_SELECTED_TEXT__":   "#818cf8",
    "__T_BG__":              "#f0f0f3",
    "__T_SIDEBAR_BG__":      "#dcdce2",
    "__T_SURFACE__":         "#ffffff",
    "__T_SURFACE2__":        "#ffffff",
    "__T_BTN_BG__":          "#ffffff",
    "__T_BTN_BORDER__":      "#cfcfd7",
    # A greyed-out accent button looks like any other greyed-out button.
    "__T_PRIMARY_OFF_BG__":  "#e6e6ea",
    "__T_PRIMARY_OFF_BORDER__": "#cfcfd7",
    # Same grey as Settings: white cards vanished on the white window.
    "__T_PANEL_BG__":        "#ececf1",
    "__T_SURFACE_HOVER__":   "#e8e8ec",
    "__T_SURFACE_CHK__":     "__ACCENT_BG__",  # expands in 2nd pass
    "__T_TOPBAR_BG__":       "#fafafa",
    "__T_PRESS__":            "#d4d4dc",
    "__T_DIALOG_BG__":       "#ffffff",
    "__T_SECTION_BG__":      "#ececf1",
    "__T_INPUT_DIS_BG__":    "#dcdce2",
    "__T_DISABLED_BG__":     "#e6e6ea",
    "__T_CARD_BG__":         "#ffffff",
    "__T_CARD_HOVER__":      "#f5f5fa",
    "__T_COMBO_BG__":        "#ffffff",
    # Borders
    "__T_BORDER__":          "#c8c8d0",
    "__T_BORDER2__":         "#cfcfd7",
    "__T_BORDER3__":         "#d2d2d9",
    "__T_BORDER_H__":        "#b0b0b8",
    "__T_BORDER_STRONG__":   "#a1a1aa",
    "__T_COMBO_BORDER__":    "#c4c4cf",
    "__T_SEC_CHK_BORDER__":  "__ACCENT__",  # expands in 2nd pass
    # Text
    "__T_TEXT__":            "#18181b",
    "__T_TEXT2__":           "#3f3f46",
    "__T_TEXT3__":           "#52525b",
    "__T_TEXT4__":           "#71717a",
    "__T_TEXT5__":           "#71717a",
    "__T_TEXT6__":           "#71717a",
    "__T_TEXT7__":           "#52525b",
    "__T_TEXT8__":           "#71717a",
    "__T_TEXT_DISABLED__":   "#8a8a94",
    "__T_PILL_FG__":         "#166534",
    "__T_PILL_BG__":         "#dcfce7",
    "__T_PILL_WARN_FG__":    "#92400e",
    "__T_PILL_WARN_BG__":    "#fef3c7",
    "__T_PILL_ERR_FG__":     "#991b1b",
    "__T_PILL_ERR_BG__":     "#fee2e2",
    "__T_PILL_PEND_FG__":    "#71717a",
    "__T_PILL_PEND_BG__":    "#e4e4e8",
    "__T_PLACEHOLDER__":     "#8a8a94",
    "__T_PLACEHOLDER_HI__":  "#7c7c86",   # search box: a little stronger
    "__T_EMPTY__":           "#71717a",
    # Interactive
    "__T_HOVER__":           "#f0f0f4",
    "__T_HOVER2__":          "#e0e0e5",
    "__T_WINBTN_PRESS__":    "#e0e0e4",
    "__T_BTN_HOVER_OVERLAY__": "rgba(0,0,0,0.04)",
    # Misc
    "__T_SCROLLBAR__":       "#c4c4cf",
    "__T_SEPARATOR__":       "#d4d4d8",
    # Log & tooltip
    "__T_LOG_BG__":          "#f0f2f5",
    "__T_LOG_TEXT__":        "#18181b",
    "__T_LOG_BORDER__":      "#d4d4d8",
    "__T_TOOLTIP_BG__":      "#ffffff",
    # Danger button states
    "__T_DANGER_HOVER__":    "#fff0f0",
    "__T_DANGER_PRESS__":    "#ffe0e0",
    "__T_ENVDEL_PRESS__":    "#fff0f0",
    # New semantic tokens
    "__T_STAT_BG__":         "#f0f0f4",
    "__T_CAT_BADGE_FG__":    "#3730a3",
    "__T_CAT_BADGE_BG__":    "#e0e7ff",
}

_STOCK_LIGHT_TOKENS = LIGHT_TOKENS.copy()
_PAPER_TOKENS = {k: _paper_tint(v) for k, v in LIGHT_TOKENS.items()}
_PAPER_TOKENS.update({
    "__T_NAME_SELECTION__": "__ACCENT__",
    "__T_SELECTED_TEXT__":  "__ACCENT2__",
    # Hints and greyed-out labels are text: the ramp would leave them as
    # pale as a border.
    "__T_TEXT_DISABLED__":  "#968668",
    "__T_PLACEHOLDER__":    "#8f8068",
    "__T_PLACEHOLDER_HI__": "#7d6e58",
    "__T_CAT_BADGE_FG__":   "#5a482c",
    "__T_CAT_BADGE_BG__":   "#ebdfc6",
    "__T_PANEL_BG__":       "#efe7d8",     # owner's pick, on the #fffcf5 window
})


@functools.lru_cache(maxsize=1)
def _load_stylesheet() -> str:
    """Load the QSS stylesheet from assets/nago-launcher.qss.
    Result is cached (lru_cache) — the file never changes at runtime; theme
    and accent substitutions happen on a copy in _apply_stylesheet.
    Falls back to an empty string so the app still launches if the file is missing."""
    qss_path = _nago_asset("assets", "nago-launcher.qss")
    try:
        return qss_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        import sys
        print(f"Warning: stylesheet not found at {qss_path}", file=sys.stderr)
        return ""


def _hex_to_rgba(hex_color: str, opacity: float) -> str:
    """Convert a #rrggbb hex color to an rgba() string for QSS."""
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{opacity})"


def _lighten_hex(hex_color: str, amount: int = 20) -> str:
    """Lighten a hex color by adding amount to each RGB channel (clamped to 255)."""
    c = QColor(hex_color)
    return QColor(min(255, c.red()+amount),
                  min(255, c.green()+amount),
                  min(255, c.blue()+amount)).name()


def _darken_hex(hex_color: str, amount: int = 20) -> str:
    """Darken a hex color by subtracting amount from each RGB channel (clamped to 0)."""
    c = QColor(hex_color)
    return QColor(max(0, c.red()-amount),
                  max(0, c.green()-amount),
                  max(0, c.blue()-amount)).name()


CARD_W = DEFAULTS["card_width"]
COVER_H = CARD_W * 3 // 2   # outer 2:3 card
CARD_H = COVER_H              # no strip — name lives inside cover over gradient
CARD_RADIUS  = round(CARD_W * 0.0667)  # ~12px at 175px; scales with card width
COVER_RADIUS = CARD_RADIUS - 2          # inner edge; offset by the 2px card border


def cover_rect(width: int, height: int) -> QRect:
    """Compose for the inner image area so painting needs no second resize."""
    return QRect(1, 1, width - 2, height - 1)


def _apply_card_width(width: int):
    """Update all CARD_W-derived module globals. Call before reload()."""
    global CARD_W, COVER_H, CARD_H, CARD_RADIUS, COVER_RADIUS
    CARD_W       = max(CARD_WIDTH_MIN, min(CARD_WIDTH_MAX, int(width)))
    COVER_H      = CARD_W * 3 // 2
    CARD_H       = COVER_H
    CARD_RADIUS  = round(CARD_W * 0.0667)
    COVER_RADIUS = CARD_RADIUS - 2
    _SHADOW_CACHE.clear()


def _pill_sizes() -> tuple[int, int, int, int, int]:
    """Return (icon_px, text_px, pad_v, pad_h, radius) scaled to CARD_W.
    Baseline: icon=13, text=14, pad=4/9, radius=6 at CARD_W=185."""
    scale   = CARD_W / 185.0
    icon_px = max(10, round(13 * scale))
    text_px = max(MIN_TEXT_PX, round(14 * scale))
    pad_v   = max(3,  round(4  * scale))
    pad_h   = max(6,  round(9  * scale))
    radius  = max(4,  round(6  * scale))
    return icon_px, text_px, pad_v, pad_h, radius


_SHADOW_CACHE: dict[tuple, "QPixmap"] = {}
_SHADOW_BLUR  = 16   # logical px
_SHADOW_OY    =  6   # downward offset
_SHADOW_M     = _SHADOW_BLUR + 6   # margin around card


def _build_shadow_pixmap(card_w: int, card_h: int, radius: int) -> "QPixmap":
    """Render a proper Gaussian drop-shadow using Pillow.
    Falls back to a simple radial gradient if Pillow is unavailable."""
    screen = QApplication.primaryScreen()
    dpr    = screen.devicePixelRatio() if screen else 1.0
    blur   = _SHADOW_BLUR
    oy     = _SHADOW_OY
    m      = _SHADOW_M
    pw_l   = card_w + m * 2
    ph_l   = card_h + m * 2 + oy
    pw_p   = round(pw_l * dpr)
    ph_p   = round(ph_l * dpr)

    try:
        from PIL import Image, ImageFilter, ImageDraw
        blur_p   = max(1, round(blur * dpr * 0.55))
        r_p      = round(radius * dpr)
        x0, y0   = round(m * dpr), round((m + oy) * dpr)
        x1, y1   = x0 + round(card_w * dpr), y0 + round(card_h * dpr)

        mask = Image.new("L", (pw_p, ph_p), 0)
        draw = ImageDraw.Draw(mask)
        try:
            draw.rounded_rectangle([x0, y0, x1, y1], radius=r_p, fill=225)
        except AttributeError:
            draw.rectangle([x0, y0, x1, y1], fill=230)   # Pillow < 8.2 fallback

        blurred  = mask.filter(ImageFilter.GaussianBlur(radius=blur_p * 0.5))
        black    = Image.new("L", (pw_p, ph_p), 0)
        shadow   = Image.merge("RGBA", [black, black, black, blurred])
        raw      = shadow.tobytes()
        qimg     = QImage(raw, pw_p, ph_p, pw_p * 4,
                          QImage.Format.Format_RGBA8888)
        # Keep a reference so the buffer isn't freed before QPixmap copies it
        qimg._raw = raw
        px = QPixmap.fromImage(qimg)

    except ImportError:
        # Pillow not installed — plain semi-transparent rect as last resort
        px = QPixmap(pw_p, ph_p)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setPen(QPen(Qt.PenStyle.NoPen))
        p.setBrush(QColor(0, 0, 0, 80))
        p.drawRoundedRect(
            QRectF(round(m * dpr), round((m + oy) * dpr),
                   round(card_w * dpr), round(card_h * dpr)),
            radius * dpr, radius * dpr)
        p.end()

    px.setDevicePixelRatio(dpr)
    return px


def _card_shadow_px() -> "QPixmap":
    screen = QApplication.primaryScreen()
    dpr    = round((screen.devicePixelRatio() if screen else 1.0) * 4) / 4
    key    = (CARD_W, CARD_H, CARD_RADIUS, dpr)
    if key not in _SHADOW_CACHE:
        _SHADOW_CACHE[key] = _build_shadow_pixmap(CARD_W, CARD_H, CARD_RADIUS)
    return _SHADOW_CACHE[key]


def _apply_palette(app: "QApplication", cfg: dict):
    """Set Qt's application-wide QPalette for dark or light theme.
    Called from _apply_stylesheet — no need to call directly."""
    global _active_dark, _active_light
    theme = get_setting("theme", cfg)
    _active_dark = "midnight" if theme == "midnight" else "dark"
    DARK_TOKENS.update(_MIDNIGHT_TOKENS if theme == "midnight" else _STOCK_TOKENS)
    _active_light = "paper" if theme == "paper" else "light"
    LIGHT_TOKENS.update(_PAPER_TOKENS if theme == "paper" else _STOCK_LIGHT_TOKENS)
    accent = get_setting("accent_color", cfg)
    pal = QPalette()
    _c  = QColor
    if theme in LIGHT_THEMES:
        _c = lambda _h: QColor(_light_tint(_h))
        pal.setColor(QPalette.ColorRole.Window,          _c("#f0f0f3"))
        pal.setColor(QPalette.ColorRole.WindowText,      _c("#18181b"))
        pal.setColor(QPalette.ColorRole.Base,            _c("#ffffff"))
        pal.setColor(QPalette.ColorRole.AlternateBase,   _c("#ececf1"))
        pal.setColor(QPalette.ColorRole.ToolTipBase,     _c("#ffffff"))
        pal.setColor(QPalette.ColorRole.ToolTipText,     _c("#18181b"))
        pal.setColor(QPalette.ColorRole.Text,            _c("#18181b"))
        pal.setColor(QPalette.ColorRole.Button,          _c("#ffffff"))
        pal.setColor(QPalette.ColorRole.ButtonText,      _c("#18181b"))
        pal.setColor(QPalette.ColorRole.BrightText,      _c("#000000"))
        pal.setColor(QPalette.ColorRole.Link,            _c(accent))
        pal.setColor(QPalette.ColorRole.Highlight,       _c(accent))
        pal.setColor(QPalette.ColorRole.HighlightedText, QColor(_on_accent(accent)))
        # Placeholder text — kept in sync with the __T_PLACEHOLDER__ QSS token
        # (light). See dark-theme branch for why both exist.
        pal.setColor(QPalette.ColorRole.PlaceholderText, _c(LIGHT_TOKENS["__T_PLACEHOLDER__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text,       _c(LIGHT_TOKENS["__T_TEXT_DISABLED__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, _c(LIGHT_TOKENS["__T_TEXT_DISABLED__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, _c(LIGHT_TOKENS["__T_TEXT_DISABLED__"]))
    else:
        _c = lambda _h: QColor(_tint(_h))
        pal.setColor(QPalette.ColorRole.Window,          _c("#18181b"))
        pal.setColor(QPalette.ColorRole.WindowText,      _c("#f4f4f5"))
        pal.setColor(QPalette.ColorRole.Base,            _c("#2d2d32"))
        pal.setColor(QPalette.ColorRole.AlternateBase,   _c("#222227"))
        pal.setColor(QPalette.ColorRole.ToolTipBase,     _c("#2d2d32"))
        pal.setColor(QPalette.ColorRole.ToolTipText,     _c("#f4f4f5"))
        pal.setColor(QPalette.ColorRole.Text,            _c("#f4f4f5"))
        pal.setColor(QPalette.ColorRole.Button,          _c("#2d2d32"))
        pal.setColor(QPalette.ColorRole.ButtonText,      _c("#f4f4f5"))
        pal.setColor(QPalette.ColorRole.BrightText,      _c("#ffffff"))
        if theme == "midnight":
            pal.setColor(QPalette.ColorRole.Base, _c("#171718"))
            pal.setColor(QPalette.ColorRole.Link, QColor(ACCENT_COLORS.get(accent, DEFAULT_ACCENT2)))
            pal.setColor(QPalette.ColorRole.Highlight, QColor(accent))
            pal.setColor(QPalette.ColorRole.HighlightedText, QColor(_on_accent(accent)))
        else:
            pal.setColor(QPalette.ColorRole.Link, _c("#818cf8"))
            pal.setColor(QPalette.ColorRole.Highlight, _c("#6366f1"))
            pal.setColor(QPalette.ColorRole.HighlightedText, _c("#ffffff"))
        # Placeholder text — kept in sync with the __T_PLACEHOLDER__ QSS token
        # (dark). QSS-styled inputs use placeholder-text-color from the
        # stylesheet; this palette role covers the manually-painted name field.
        pal.setColor(QPalette.ColorRole.PlaceholderText, _c(DARK_TOKENS["__T_PLACEHOLDER__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text,       _c(DARK_TOKENS["__T_TEXT_DISABLED__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, _c(DARK_TOKENS["__T_TEXT_DISABLED__"]))
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, _c(DARK_TOKENS["__T_TEXT_DISABLED__"]))
    app.setPalette(pal)


# Outer height in logical pixels, shared by single-line fields and choice bars.
FIELD_HEIGHT = 34


def _apply_stylesheet(app: "QApplication", cfg: dict):
    """Load QSS, substitute theme tokens then accent tokens, apply to app.
    Also updates the QPalette via _apply_palette."""
    _apply_card_width(get_setting("card_width", cfg))
    theme   = get_setting("theme", cfg)
    accent  = get_setting("accent_color", cfg)
    previous = (app.property("nagoPalette"), app.property("nagoOnAccent"))
    app.setProperty("nagoPalette", theme)
    app.setProperty("nagoOnAccent", _on_accent(accent))
    # Existing custom widgets branch on dark versus light.
    app.setProperty("nagoTheme", "light" if theme in LIGHT_THEMES else "dark")
    _apply_palette(app, cfg)
    # The lighter accent variants wash out on Light and Paper. Selected and
    # hovered items use the accent itself there, dark enough to read.
    accent2 = _accent_text(accent)
    app.setProperty("nagoAccent",  accent)
    app.setProperty("nagoAccent2", accent2)

    tokens = LIGHT_TOKENS if theme in LIGHT_THEMES else DARK_TOKENS
    style  = _load_stylesheet()
    # Pass 1: theme tokens (some light values contain __ACCENT__ for 2nd-pass expansion)
    for token, value in tokens.items():
        style = style.replace(token, value)
    # Pass 2: accent tokens
    style = (style
             .replace("__ACCENT__",       accent)
             .replace("__ON_ACCENT__",    _on_accent(accent))
             .replace("__ACCENT2__",      accent2)
             .replace("__ACCENT_LIGHT__", _lighten_hex(accent, 35))
             .replace("__ACCENT_DARK__",  _darken_hex(accent, 20))
             .replace("__ACCENT_BG__",    _hex_to_rgba(accent, 0.18))
             .replace("__ACCENT_BG2__",   _hex_to_rgba(accent, 0.3))
             .replace("__FIELD_CONTENT__", f"{FIELD_HEIGHT - 2 * (1 + 4)}px")
             .replace("__CARD_RADIUS__",  f"{CARD_RADIUS}px"))
    # Fixed-height buttons marked by _tight_btn: their height is set, so the
    # QSS's 8 px top/bottom padding only ate the text's room (a 32 px button
    # left 14 px for 16 px text, cutting the g / p / y). ID + property beats
    # the plain #secondary / #primary rule.
    style += ('\nQPushButton#secondary[tight="true"], QPushButton#primary[tight="true"]'
              ' { padding-top: 0px; padding-bottom: 0px; }\n')
    restyle_app(app, style)
    # Preview, Cancel and Save all come through here. Compare with the
    # displayed palette, since the saved setting can lag behind a preview.
    if previous != (theme, _on_accent(accent)) and (previous[0] is not None or app.topLevelWidgets()):
        from .icons import refresh_ph_icons
        refresh_ph_icons()


def restyle_app(app, style: str) -> None:
    """app.setStyleSheet with Python's cycle collector held off.

    Restyling walks every live widget, running NAGO's Python event handlers
    as it goes. A closed dialog that only reference cycles keep alive can be
    collected inside one of those handlers, deleting widgets Qt is still
    walking: a segfault. So collect first, then keep the collector paused
    until Qt is done."""
    gc.collect()
    was_on = gc.isenabled()
    gc.disable()
    try:
        app.setStyleSheet(style)
    finally:
        if was_on:
            gc.enable()


# ── Card look (Settings › Library) ────────────────────────────────────────────
# Card details: name, playtime badge and the dark name-fade appear only on the
# card under the pointer, so the grid shows the cover art itself instead of
# the same three layers on every card. Set from the config by LibraryPage.
_CARD_HOVER_DETAILS = True


def _set_card_style_flags(cfg: dict) -> None:
    global _CARD_HOVER_DETAILS
    _CARD_HOVER_DETAILS = bool(get_setting("card_hover_details", cfg))
