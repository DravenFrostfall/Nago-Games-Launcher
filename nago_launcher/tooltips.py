"""Every tooltip in NAGO: the box that shows them, and their text.

How a tip is written (tip_html turns it into the styled box):
  - A blank line ("\n\n") starts a new paragraph, with a gap above it.
  - With more than one paragraph, the first is the headline, in bold.
  - "Label: ..." at the start of a paragraph shows the label in colour
    (the colon is dropped), for options inside one tip: "By NAGO: ...".
  - `backticks` mark technical text (variables, commands, file names),
    shown in a monospace amber.
  - A single "\n" is a plain line break, for short lists.
  - Paths are shown as breadcrumbs (~ › .cache › nago-launcher), wherever
    they appear — see crumbs(). Write them as plain paths.
Plain text only: < and > are shown as typed.
"""

import html
import re

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QHeaderView, QLabel, QTabBar, QVBoxLayout,
    QWidget,
)

from .config import DEFAULTS
from .theme import _current_theme, _light_tint, DARK_TOKENS, LIGHT_TOKENS


# ── Rendering ─────────────────────────────────────────────────────────────────
_COLORS = {   # (dark, light)
    "text":  ("#e4e4e7", "#27272a"),
    "head":  ("#ffffff", "#09090b"),
    "label": ("#c4b5fd", "#6d28d9"),
    "code":  ("#fcd34d", "#b45309"),
    # Breadcrumb arrows: the text colour 25% of the way to the box's own
    # background (#1f1f24 / #ffffff), so folder names read as separate
    # words without the arrows going faint.
    "arrow": ("#b3b3b6", "#5d5d5f"),
}
_LABEL_RE = re.compile(r"^([A-Z0-9][^:\n`']{0,19}):\s+")
_CODE_RE = re.compile(r"`([^`]+)`")
# A path inside a sentence: starts with / or ~/ (or a drive letter, C:\),
# has at least two parts, and stops at a space or punctuation. Not a URL
# (no word character or ":" right before it). A line that is nothing but a
# path may contain spaces (_WHOLE_PATH_RE).
_PATH_RE = re.compile(r"(?<![\w:/~])(?:~/|/|[A-Za-z]:\\)[^\s,;()`'\"<>]*[/\\][^\s,;()`'\"<>]*")
_WHOLE_PATH_RE = re.compile(r"^\s*(?:~/|/|[A-Za-z]:\\)\S.*[/\\].*$")
_CRUMB = "\u00a0› "


def crumbs(path: str) -> str:
    """A path as breadcrumbs: /home/me/.cache/nago → ~ › .cache › nago.
    No-break spaces inside each folder name, so a long path only wraps
    after a "›". Trailing punctuation of a sentence stays outside."""
    import os
    tail = ""
    while path and path[-1] in ".:!?":
        tail = path[-1] + tail
        path = path[:-1]
    home = os.path.expanduser("~").rstrip("/")
    if home and (path == home or path.startswith(home + "/")):
        path = "~" + path[len(home):]
    parts = [x.replace(" ", "\u00a0") for x in re.split(r"[/\\]+", path) if x]
    return _CRUMB.join(parts) + tail


def _is_path_tip(text: str) -> bool:
    """The tip's first paragraph is nothing but paths, one per line (raw
    or already as breadcrumbs). Only those get the wider box: prose keeps
    its usual width, so ordinary tooltips look exactly as before."""
    first = (text or "").strip().split("\n\n", 1)[0]
    lines = [ln.strip() for ln in first.split("\n") if ln.strip()]
    if not lines or text.lstrip().startswith("<"):
        return False
    return all((_WHOLE_PATH_RE.match(ln) and "  " not in ln)
               or ("›" in ln and ". " not in ln) for ln in lines)


_INLINE_PATH_RE = re.compile(r"`?(" + _PATH_RE.pattern + r")`?")
_LABEL_ONLY_RE = re.compile(r"^[A-Z0-9][^:\n`']{0,19}:$")


def _crumb_paths(text: str) -> str:
    """Every path in a tip's text as breadcrumbs (see crumbs), each on a
    line of its own: text before it moves up, text after it moves down
    (", one subfolder per game." → "One subfolder per game."). Only a
    paragraph's "Label:" may share the path's line. Backticks around a
    path are dropped — breadcrumbs are prose, not code."""
    out = []
    for line in text.split("\n"):
        if _WHOLE_PATH_RE.match(line) and "  " not in line.strip():
            out.append(crumbs(line.strip()))
            continue
        if not _INLINE_PATH_RE.search(line):
            out.append(line)
            continue
        parts = _INLINE_PATH_RE.sub(lambda m: "\n\x00" + crumbs(m.group(1)).rstrip(".:!?") + "\n",
                                    line).split("\n")
        pieces = []
        for piece in parts:
            if piece.startswith("\x00"):
                pieces.append(piece[1:])
                continue
            raw = piece.strip()
            piece = raw.lstrip(",;—–-").strip()
            if not piece or piece in ".:!?":
                continue
            # A clause cut loose from its comma reads as a new sentence;
            # a plain continuation ("to …") stays lowercase.
            if piece != raw:
                piece = piece[:1].upper() + piece[1:]
            pieces.append(piece)
        # "Folder:" stays in front of its path, on the same line.
        merged = []
        for piece in pieces:
            if merged and _LABEL_ONLY_RE.match(merged[-1]):
                merged[-1] = merged[-1] + " " + piece
            else:
                merged.append(piece)
        out.extend(merged)
    return "\n".join(out)


def tip_html(text: str, light: bool = False) -> str:
    """A tip's plain text (see the module notes) as the box's rich text.
    Text that already is HTML (starts with "<") is passed through."""
    if not text:
        return ""
    if text.lstrip().startswith("<"):
        return text
    c = {k: _light_tint(v[1]) if light else v[0] for k, v in _COLORS.items()}
    text = _crumb_paths(text)
    paras = [p.strip("\n") for p in text.split("\n\n") if p.strip()]
    out = []
    for i, para in enumerate(paras):
        m = _LABEL_RE.match(para)
        label = ""
        if m and len(paras) > 1:
            label = (f'<span style="color:{c["label"]}; font-weight:700;">'
                     f'{html.escape(m.group(1))}</span>&nbsp; ')
            para = para[m.end():]
            para = para[:1].upper() + para[1:]
        body = html.escape(para)
        body = _CODE_RE.sub(
            lambda mm: f'<span style="font-family:monospace; color:{c["code"]};">'
                       f'{mm.group(1)}</span>', body)
        body = body.replace(_CRUMB, f'<span style="color:{c["arrow"]};">\u00a0›</span> ')
        body = body.replace("\n", "<br>")
        if i == 0 and len(paras) > 1 and not label:
            body = f'<span style="font-weight:600; color:{c["head"]};">{body}</span>'
        gap = 0 if i == len(paras) - 1 else 8
        out.append(f'<p style="margin:0 0 {gap}px 0;">{label}{body}</p>')
    return f'<div style="color:{c["text"]};">' + "".join(out) + "</div>"


class NAGOToolTip(QWidget):
    """Custom rounded tooltip popup (frameless + translucent).

    Native QToolTip windows are opaque top-levels — QSS border-radius on
    them paints square corner artifacts, so rounded tooltips require a
    custom widget, same recipe as the context menus. On Wayland the popup
    is re-parented to the hovered widget's top-level window on every show
    so Qt anchors it as a proper xdg_popup instead of guessing a transient
    parent.

    Colors are read live from DARK_TOKENS/LIGHT_TOKENS at show/paint time,
    so theme switches need no extra wiring.
    """

    _MAX_W = 470  # popup max width; label wraps inside (420 at 14 px, scaled with the font)
    # A tip that is just a path (or a list of them) may grow wider, so most
    # paths sit on one line; a very long one still wraps after a "›".
    _MAX_W_PATH = 820
    _FONT_PX = 15
    _H_PAD = 15   # horizontal layout margin; content budget = _MAX_W - 2*_H_PAD
    # Soft shadow, drawn by paintEvent in a transparent margin this wide around
    # the box — the same rings as the dropdown menus (combos.py). The window is
    # this much bigger on every side; show_for() offsets it so the BOX sits
    # where it always did.
    _SHADOW = 8
    # No compositor shadow on top of ours, and never catch the mouse — the
    # margin is invisible, and a tip under the cursor would steal its hover.
    _FLAGS = (Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
              | Qt.WindowType.NoDropShadowWindowHint
              | Qt.WindowType.WindowTransparentForInput)

    def __init__(self):
        super().__init__(None, self._FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._lbl = QLabel(self)
        self._lbl.setTextFormat(Qt.TextFormat.RichText)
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
        _s = self._SHADOW
        _lay.setContentsMargins(self._H_PAD + _s, 11 + _s, self._H_PAD + _s, 11 + _s)
        _lay.addWidget(self._lbl)

    def _tokens(self) -> dict:
        return LIGHT_TOKENS if _current_theme() == "light" else DARK_TOKENS

    def paintEvent(self, ev):
        _tk = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        _light = _tk is LIGHT_TOKENS
        s = self._SHADOW
        box = QRectF(self.rect()).adjusted(s, s, -s, -s)
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(s, 0, -1):
            sp = QPainterPath()
            sp.addRoundedRect(box.adjusted(-i, -i, i, i), 9 + i * 0.5, 9 + i * 0.5)
            p.fillPath(sp, QColor(0, 0, 0, int((35 if _light else 55) * (1 - i / s) ** 2)))
        p.setPen(QPen(QColor(_light_tint("#d4d4dc") if _light else "#3d3d48"), 1))
        p.setBrush(QBrush(QColor(_light_tint("#ffffff") if _light else "#1f1f24")))
        p.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)

    def show_for(self, widget: QWidget, text: str, global_pos: QPoint):
        # Re-parent to the hovered widget's top-level window so Wayland
        # gets a real popup anchor. setParent() resets window flags and
        # attributes — re-apply them.
        _win = widget.window()
        if self.parent() is not _win:
            self.setParent(_win, self._FLAGS)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        _tk = self._tokens()
        # Repeat the measured font size here. On polish, the app-wide QWidget
        # stylesheet would otherwise override the label's explicit QFont.
        self._lbl.setStyleSheet(
            f"color: {_tk['__T_TEXT__']}; background: transparent; "
            f"font-size: {self._FONT_PX}px;")
        self._lbl.setText(tip_html(text, _tk is LIGHT_TOKENS))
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
        _budget = (self._MAX_W_PATH if _is_path_tip(text) else self._MAX_W) - 2 * self._H_PAD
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
        # Worked out for the visible box; the window starts _SHADOW earlier.
        s = self._SHADOW
        bw, bh = self.width() - 2 * s, self.height() - 2 * s
        _pos = global_pos + QPoint(2, 18)
        _scr = (widget.screen() or QApplication.primaryScreen()).availableGeometry()
        if _pos.x() + bw > _scr.right():
            _pos.setX(_scr.right() - bw)
        if _pos.y() + bh > _scr.bottom():
            _pos.setY(global_pos.y() - bh - 2)
        self.move(_pos - QPoint(s, s))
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
        # Wayland needs the host as parent while the popup is visible. Detach
        # on hide so closing a dialog cannot delete the native tooltip and
        # leave a stale SIP wrapper at QApplication teardown. setParent resets
        # flags and attributes, so restore them here and in show_for().
        if tip.parent() is not None:
            tip.setParent(None, NAGOToolTip._FLAGS)
            tip.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            tip.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)


# ── Texts ─────────────────────────────────────────────────────────────────────
# Grouped by where they show. Static tips are constants; tips that depend on
# something (a name, a state) are small functions.

# ── Main window ──
ADD_GAME = "Add game"
NEW_CATEGORY = "New category"
SETTINGS = "Settings  (Ctrl+,)"
SETTINGS_SHORT = "Ctrl+,"
LOGS_SHOW = "Show logs  (Ctrl+L)"
LOGS_HIDE = "Hide logs  (Ctrl+L)"
PLAYTIME = "Right-click to change the playtime."


def show_hidden(noun: str) -> str:
    return f"Show hidden {noun}"


def back_to(noun: str) -> str:
    return f"Back to {noun}"


# ── Add / Edit: header and Game page ──
NO_LAUNCHER = "Install Steam, Heroic or Lutris to import games. NAGO couldn’t find any of them."
NWJS_BADGE = ("This game uses the Linux version of NW.js.\n\n"
              "To switch back to Proton, turn off NW.js in Edit → Game. NAGO keeps your "
              "Proton settings and uses them if the runtime is missing.")
USE_NWJS = ("Run this RPG Maker MV/MZ game on Linux without a Wine prefix.\n\n"
            "Choose the NW.js runtime in Settings → Tools. MangoHud is unavailable in this "
            "mode.\n\n"
            "If you see a black screen or a “Failed to load” error, try turning this off. "
            "Linux treats uppercase and lowercase file names differently.\n\n"
            "NAGO falls back to Proton if the runtime is missing.")
STORE_URL = ("Paste the game’s store page link here to add “Open Store Page” to its "
             "right-click menu.")
PREFIX_SCALE = ("Make text and controls easier to read in Windows installers, utilities and "
                "programs you start with Run in prefix.\n\n"
                "NAGO adjusts the scale and substitutes Arial or Inter for missing fonts. "
                "It skips prefixes with custom DPI settings or a running game.\n\n"
                "Games launched directly and winecfg keep their usual scale. A game opened "
                "by a scaled launcher can inherit its scale.\n\n"
                "NAGO restores the settings when the program closes, or on the next startup "
                "after a crash.")
INSTALLER_JP = ("Use Japanese language settings for the installer and save them for the "
                "game.\n\n"
                "Sets `LANG=ja_JP.UTF-8`, `HOST_LC_ALL=ja_JP.UTF-8` and `LANGUAGE=ja_JP`.")


def nwjs_pill(engine: str) -> str:
    return (f"RPG Maker {engine}, running through your NW.js runtime instead of "
            "Proton.\n\nSet the runtime in Settings → Tools.")


def run_installer_browse(noun: str) -> str:
    return (f"Runs a Windows installer (.exe or .msi) inside this {noun}'s prefix.\n\n"
            f"Afterwards, pick the {noun}'s exe with Browse.")


# ── Proton page ──
WINECFG = "Open Wine's settings (winecfg) for this prefix."
WINETRICKS = "Open Winetricks to install DLLs and runtimes into this prefix."
WINETRICKS_NEEDS = ("Choose a Proton build that includes protonfixes, such as GE-Proton or "
                    "UMU-Proton.\n\n"
                    "Valve’s Proton builds don’t include the support NAGO needs to run "
                    "Winetricks.")
RUN_IN_PREFIX = ("Run another Windows program in this game’s Wine prefix.\n\n"
                 "Use this to install software the game needs, such as Ubisoft Connect.")
STOP_INSTALLER = "Force-close this installer."
STOP_RUN = "Force-close this program."
WINE_ONLY_PROTON = "Choose a Proton build to use this option. System Wine doesn’t support it."
GSTREAMER = ("Try this if videos in the game are black or broken.\n\n"
             "Plays them through GStreamer instead of Proton's newer video code. For "
             "Proton-CachyOS and GE-Proton 10. Sets `PROTON_MEDIA_FORCE_GST=1`.")
GSTREAMER_MISSING = ("This Proton build can't switch to GStreamer. GE-Proton removed it in "
                     "version 11.\n\n"
                     "If videos don't play, try Proton-CachyOS. Your choice here is kept.")
SDL = ("Try this if the game doesn't see your controller or mixes up its buttons.\n\n"
       "Proton then reads controllers through SDL. A PlayStation controller may lose "
       "extras like adaptive triggers. Sets `PROTON_USE_SDL=1`.")
SDL_MISSING = ("This Proton build doesn't have this setting. GE-Proton and Proton-CachyOS "
               "do.\n\n"
               "Your choice here is kept.")
WINED3D = ("Try this if a DirectX 10 or 11 game crashes or shows a black screen.\n\n"
           "Wine will use OpenGL in place of DXVK’s Vulkan renderer. Sets "
           "`PROTON_USE_WINED3D=1`.")
LEGACY_DX = ("Try this if an older game stutters or shows visual glitches.\n\n"
             "Uses Vulkan through DXVK and D7VK for Direct3D 8 and older. Works on "
             "GE-Proton, Proton-CachyOS and Proton Wineland.")
LEGACY_DX_DEFAULT = ("This GE-Proton build runs Direct3D 8 and older through Vulkan by "
                     "itself.\n\n"
                     "Turn it off if an old game crashes or shows glitches. Sets "
                     "`PROTON_NO_D8VK=1` and `PROTON_NO_D7VK=1`.")
WOW64 = ("Runs 32-bit games through Wine's newer wow64 mode.\n\n"
         "Sets `PROTON_USE_WOW64=1`.")
WAYLAND = ("Run the game directly on Wayland. Gamescope uses its own XWayland window.\n\n"
           "Sets `PROTON_ENABLE_WAYLAND=1` and `PROTON_USE_WAYLAND=1` for direct Proton "
           "launches.")
WAYLAND_UPSCALER = ("AI upscaling needs XWayland to capture the game window. Turn off "
                    "upscaling to use native Wayland.")
WAYLAND_FORCED_BY_HDR = ("HDR needs native Wayland when Gamescope is off.\n\n"
                         "To change this setting, turn on Gamescope or turn off HDR.")
JP_LOCALE = ("Try this if a Japanese game won’t start or shows unreadable text.\n\n"
             "Run in prefix uses this setting immediately, even before you save.\n\n"
             "Sets `LANG=ja_JP.UTF-8`, `HOST_LC_ALL=ja_JP.UTF-8` and `LANGUAGE=ja_JP`.")
NO_FSYNC = ("Used when ntsync is off or your kernel doesn't have it. If the game still "
            "freezes with ntsync off, turn this off too.\n\n"
            "Off sets `PROTON_NO_FSYNC=1`.")
NO_NTSYNC = ("Turn it off if the game freezes or crashes at startup. Needs Linux 6.14 or "
             "newer, otherwise Proton uses fsync.\n\n"
             "Off sets `PROTON_NO_NTSYNC=1`, and `PROTON_USE_NTSYNC=0` for older GE-Proton "
             "builds.")


def prefix_locked(util: str, path: str) -> str:
    where = f"\n\n{path}" if path else ""
    return (f"Chosen when this {util} was added. To use another prefix, "
            f"remove it and add it again.{where}")


def prefix_new(util: str) -> str:
    return (f"Makes its own prefix. You can delete it later from this {util}'s "
            "right-click menu.")


def prefix_shared(util: str) -> str:
    return f"Shares this existing prefix. NAGO won't create or delete it for this {util}."


def run_installer(noun: str) -> str:
    return (f"Run a Windows installer (.exe or .msi) inside this {noun}'s prefix.\n\n"
            "Install into a folder inside your home folder, or NAGO can't see the "
            "files afterwards.")


# ── Display page ──
HDR = ("Switch compatible monitors to HDR while the game runs.\n\n"
       "NAGO uses `kscreen-doctor` on KDE Plasma or `gdctl` on GNOME 48 and newer. Without "
       "either tool, NAGO can’t switch the display.\n\n"
       "Direct Proton launches use native Wayland and HDR. With Gamescope, Gamescope "
       "handles HDR instead.")
HDR_STEAM = ("Switch your display to HDR while the game runs and add HDR settings to the "
             "launch options below.\n\n"
             "Copy the updated line into Steam. Display switching requires `kscreen-doctor` "
             "on KDE Plasma or `gdctl` on GNOME 48 or newer.")
HDR_UPSCALER = ("Turn off AI upscaling to use HDR. The upscaler captures an XWayland "
                "window, while direct HDR needs native Wayland.")
GAMESCOPE = ("Run the game in Gamescope at your main display’s resolution.\n\n"
             "If you enable HDR and your Gamescope version supports it, NAGO adds "
             "`--hdr-enabled` and sets `DXVK_HDR=1` for Proton.")
GAMESCOPE_MISSING = ("Install Gamescope with your distribution’s package manager, then "
                     "reopen this window.\n\n"
                     "On Fedora, run `sudo dnf install gamescope`.")
GAMESCOPE_UPSCALER = ("Turn off AI upscaling to use Gamescope. The upscaler can’t capture "
                      "the game inside Gamescope’s window.")
MANGOHUD = ("Cap the frame rate with MangoHud. Works on every graphics API: DirectX, "
            "Vulkan and OpenGL. With the Overlay switch off, MangoHud runs hidden just "
            "for the cap. Choose No FPS cap to leave the frame rate alone.")
MANGOHUD_MISSING = ("Install MangoHud with your distribution’s package manager, then reopen "
                    "this window.\n\n"
                    "On Fedora, run `sudo dnf install mangohud`.")
OVERLAY = ("Show MangoHud's performance overlay (FPS, frame times, GPU and CPU), "
           "whichever frame limiter you choose. "
           "With the Proton limiter, MangoHud only draws: the cap stays with DXVK or "
           "VKD3D-Proton.\n\n"
           "Prefer DXVK's own HUD? Turn this off and add `DXVK_HUD=fps` in "
           "Environment variables (DirectX 8–11 games only).")
PROTON_FPS = ("Cap the frame rate inside DXVK (DirectX 8–11) and VKD3D-Proton "
              "(DirectX 12). Vulkan and OpenGL games aren't capped by this: choose "
              "MangoHud for those.\n\n"
              "A DXVK_FRAME_RATE, VKD3D_FRAME_RATE or DXVK_CONFIG maxFrameRate you type "
              "in Environment variables wins over the limit picked here, and so does an "
              "fps_limit in a MANGOHUD_CONFIG you type while the overlay is on.")
PROTON_FPS_UNAVAILABLE = ("Requires Proton with DXVK or VKD3D-Proton. With System Wine or "
                          "WineD3D, MangoHud applies the limit in the background if available.")
PROTON_FPS_LIMIT = ("Set the DirectX frame limit for this game. No FPS cap disables the "
                    "Proton limit. MangoHud’s Shift+F1 shortcut won’t change this limit.")
FPS_LIMIT = ("Limit this game’s frame rate with MangoHud.\n\n"
             "Press Shift+F1 to cycle through your `fps_limit` values and 240 FPS. Your "
             "MangoHud config file stays unchanged.\n\n"
             "The limit works with the overlay off. Press Right Shift+F12 to show it. If "
             "you set `MANGOHUD=0`, turn on the Overlay switch to use the limit.")
NWJS_NO_MANGOHUD = ("MangoHud can cause NW.js to freeze at startup.\n\n"
                    "Turn off the NW.js runtime to use MangoHud. NAGO keeps your "
                    "preference.")
FSR4 = ("Use the latest FSR 4 version your Proton build provides in games that support FSR "
        "3.1 or newer.\n\n"
        "Requires GE-Proton or Proton-CachyOS. To request a specific version, add a "
        "variable such as `PROTON_FSR4_UPGRADE=4.0.0`.")
OPTISCALER = ("Use OptiScaler to replace the game’s built-in upscaler. Press Insert while "
              "playing to open its menu.\n\n"
              "NAGO: NAGO's copy goes beside the game while it runs, with this game's own "
              "settings. Supports ASI loading and OptiPatcher. Stable or nightly is picked "
              "in Settings → Tools.\n\n"
              "Proton: Proton's own copy, installed in the prefix, so launchers load it too. "
              "Needs GE-Proton 11 or newer or Proton-CachyOS, and only offers `dxgi`, "
              "`d3d12`, `dbghelp` and `winmm`.\n\n"
              "If NAGO's copy isn't downloaded, Proton's is used.\n\n"
              "Enable FSR4 Upgrade to use FSR 4 through OptiScaler.")
OPTI_METHOD = ("Choose how the game loads OptiScaler.\n\n"
               "In DLL mode, NAGO gives OptiScaler the DLL name you choose. In ASI mode, a "
               "separate loader opens `OptiScaler.asi`.\n\n"
               "Check the game’s OptiScaler wiki page for compatible names.")
OPTI_AS_DLL = ("OptiScaler goes next to the game's exe under this name.\n\n"
               "Use the name the game's OptiScaler wiki page gives.")
OPTI_AS_ASI = ("Choose the DLL name for the loader that opens `OptiScaler.asi`.\n\n"
               "Auto reuses an existing ASI loader if it finds one. Otherwise, NAGO adds "
               "its own under the first available name.")
OPTIPATCHER = ("Enable DLSS and frame generation in supported games without changing how "
               "the game identifies your GPU.\n\n"
               "Check OptiPatcher’s compatibility list. A game update can break support.")
OPTI_INI_EDIT = ("Open this game's OptiScaler.ini in your text editor.\n\n"
                 "While the game runs, this is the file OptiScaler reads.")
OPTI_INI_RESET = ("Reset this game's OptiScaler settings. The next launch starts from "
                  "OptiScaler's defaults.")
UPSCALE = ("Runs linux-rt-upscaler next to the game, for AI upscaling of the game "
           "window.\n\n"
           "For Proton and GOG games, NAGO sets `PROTON_ENABLE_WAYLAND=0` so the "
           "upscaler can capture the window.\n\n"
           "Needs the `upscale` command (`pipx install linux-rt-upscaler`).")
UPSCALE_MISSING = ("rt-upscaler isn't installed.\n\n"
                   "Install it with `pipx install linux-rt-upscaler`, then reopen this "
                   "window.")
UPSCALE_MODEL = ("Choose how much processing time to spend on image quality.\n\n"
                 "For speed, try veryfast, faster or fast (the default). For more detail, "
                 "try 3x12 through 8x32. Start with 4x24 for a balance.")


def hdr_monitors(names: list) -> str:
    return ("HDR monitors found:\n" + "\n".join(names)) if names else "No HDR monitors found."


def upscale_crop(side: str) -> str:
    return (f"Pixels to cut from the {side} edge of the game window before upscaling.\n\n"
            "Use it when the game shows a menu bar (System, Help...) or a status bar "
            "inside its window, so it doesn't get upscaled too. Wine's menu bar is "
            "usually about 20.\n\n"
            "Find the value by trial. Empty means no crop.")


# ── Launch page ──
LAUNCH_ARGS = ("Enter extra options to pass to the game when it starts. For Steam games, "
               "use Steam’s Launch Options.")
ENV_VARS = ("Set variables for this game, such as `DXVK_HUD=fps`. Put quotes around values "
            "that contain spaces.\n\n"
            "Game settings override matching global variables. NAGO manages some variables "
            "itself, including `WINEPREFIX`.")
PRE_LAUNCH = "A command that runs once before the game starts."
POST_EXIT = "A command that runs once after the game closes."
def dll_hint_found(dlls: list) -> str:
    """The Launch tab's DLL line: mod-loader DLLs Wine would skip."""
    names = ", ".join(f"`{d}.dll`" for d in dlls)
    return ("Mod-loader DLLs in the game folder\n\n"
            f"{names}\n\n"
            "Not overridden: Wine loads its own copy of these, so the mod they "
            "belong to won't start.\n\n"
            "Add overrides: lists them in `WINEDLLOVERRIDES` as `n,b`, the game "
            "folder's copy first, Wine's own if that fails.")


def dll_hint_bad(group: str) -> str:
    """The Launch tab's DLL line: a WINEDLLOVERRIDES group Wine ignores."""
    return ("Wine ignores part of WINEDLLOVERRIDES\n\n"
            f"`{group}`\n\n"
            "Modes: `n` (the game's copy), `b` (Wine's own), `n,b`, `b,n`, or "
            "empty to turn the DLL off.")


ADD_OVERRIDES = ("Add these DLLs to `WINEDLLOVERRIDES`. The `n,b` setting tells Wine to try "
                 "the game’s copy first and fall back to its own.")
GAME_USES = ("NAGO estimates which graphics API the game uses from its running processes. "
             "The highlight shows the most recent result.")
GAME_USES_DX7 = ("2D DirectDraw, or Direct3D 3 to 7.\n\n"
                 "Run the game once with Legacy DirectX on to find out which.")
GAME_USES_DD2D = "Legacy DirectX doesn't help 2D games."
SHADERS_CLOSE_GAME = "Close the game first."
SHADER_CACHE_PER_GAME = ("Give each game its own shader cache.\n\n"
                         "Games can stutter while building shaders. With a shared cache, "
                         "one game can push out another game’s shaders. Separate caches can "
                         "reduce that stutter but may use more disk space.\n\n"
                         "Check the size or clear a game’s cache in Edit Game → Launch. "
                         "Each game has a folder under ~/.cache/nago-launcher/shadercache.\n\n"
                         "If you’ve already increased `MESA_SHADER_CACHE_MAX_SIZE`, a "
                         "shared cache may be enough.")
SHADERS_CLEAR = ("Delete this game’s cached shaders. The game may stutter at first while it "
                 "rebuilds them.")
COMET = ("Use comet for GOG features such as achievements, friends and online lobbies.\n\n"
         "Install comet and sign in to GOG in Settings → Tools. NAGO starts comet with the "
         "game. If comet or your sign-in is missing, the game can still run without those "
         "features.")

# ── Steam launch options ──
ST_GAMESCOPE = ("Runs the game inside Gamescope.\n\n"
                "Adds `gamescope -W <w> -H <h> -r <hz> -f -- %command%`.")
ST_GS_W = "Output width, in pixels (`gamescope -W`)."
ST_GS_H = "Output height, in pixels (`gamescope -H`)."
ST_GS_R = "Refresh rate, in Hz (`gamescope -r`)."
ST_MANGOHUD = ("Show performance stats while you play.\n\n"
               "NAGO adds `MANGOHUD=1` or runs `mangohud` inside Gamescope so the overlay "
               "appears on the game.")
ST_SDL = ("Try this if the game doesn't see your controller or mixes up its buttons.\n\n"
          "Proton then reads controllers through SDL instead of Steam Input. Works on "
          "GE-Proton and Proton-CachyOS. Adds `PROTON_USE_SDL=1`.")
ST_LEGACY_DX = (LEGACY_DX + "\n\n"
                "GE-Proton 11-14 and newer do this by themselves. To turn it off there, add "
                "`PROTON_NO_D8VK=1 PROTON_NO_D7VK=1` to Environment variables.")
ST_NO_FSYNC = ("Turns off fsync. Try it if turning off ntsync alone doesn't help.\n\n"
               "Adds `PROTON_NO_FSYNC=1`.")
ST_WOW64 = ("Runs 32-bit games through Wine's newer wow64 mode.\n\n"
            "Adds `PROTON_USE_WOW64=1`.")
ST_FPS = ("Set the starting frame rate limit for Steam. Shift+F1 cycles through your "
          "configured limits and 240 FPS.\n\n"
          "If the overlay is off, NAGO runs MangoHud in the background unless you set "
          "`MANGOHUD=0`. The `read_cfg` option keeps your MangoHud settings in effect.")
ST_JP = ("Runs the game with a Japanese locale, for Japanese games that show garbled "
         "text.\n\n"
         "Adds `HOST_LC_ALL=ja_JP.UTF-8` and `LANG=ja_JP.UTF-8`. Proton needs "
         "`HOST_LC_ALL`: it starts Wine with `LC_ALL=C`, which ignores a plain "
         "`LANG`.\n\n"
         "Your system needs the ja_JP.UTF-8 locale installed.")
ST_OPTI = ("For compatible Windows games running through Steam Proton. Avoid games "
           "with anti-cheat. Save and copy the generated line to Steam Launch Options.\n\n"
           "NAGO uses a launch wrapper to add the files temporarily, with support for "
           "ASI loaders, OptiPatcher and this game's INI. Keep NAGO installed at this path.\n\n"
           "Proton uses the copy supplied by a compatible build. Select the build in Steam.")
RESHADE = ("Colour, sharpening and other effects on top of the game. Press Home in the "
           "game to open its menu.\n\n"
           "NAGO adds it when the game starts and takes it out when you quit. Your presets "
           "are kept per game: right-click the game → Open → ReShade Folder.\n\n"
           "Add-on also loads mods made for ReShade, like RenoDX. Single-player games only. "
           "Anti-cheat can ban you for it, and may object to Standard too.")
RESHADE_STEAM = RESHADE + ("\n\nAfter turning it on, copy the line below into the game's "
                           "Launch Options in Steam and save here.")
RESHADE_LOAD_AS = ("The file name the game loads ReShade under. Auto picks it from what the "
                   "game draws with. Try another if ReShade doesn't show up.\n\n"
                   "Not used together with NAGO's OptiScaler, which loads ReShade itself.")
RESHADE_ADDON_WARNING = (
    "Use this in single-player games only. Add-ons can read the game's depth and memory, and "
    "anti-cheat can ban you online for it.\n\n"
    "For anything with multiplayer, pick Standard, and only if the game allows ReShade.")
ST_ENV = ("Enter extra `VAR=value` pairs separated by spaces. Your values take precedence "
          "over matching variables in the generated line.")
ST_ARGS = ("Enter options for the game. NAGO places them after `%command%` in Steam’s "
           "launch options.")
ST_OUTPUT = ("Copy this line, then right-click the game in Steam. Open Properties → General "
             "and paste it into Launch Options.")
ST_COPY = "Copy launch options to the clipboard"
ST_COPIED = "Copied!"

# ── Save backups ──
BK_FILES_ONLY = ("Only save files are backed up. Saves stored in the Windows registry "
                 "aren’t included.")
BK_STEAM_CLOUD = "Keep a local backup even if Steam Cloud syncs this game."
BK_LINUX = "Backs up save files found in your Linux home folder."
BK_LUDUSAVI = ("Let Ludusavi find this game’s saves. NAGO uses your custom paths as a "
               "fallback.\n\n"
               "Turn this off to use only the paths you choose.")
BK_AUTO = "Back up this game’s saves automatically when you close it."
BK_MATCH_UNCONFIRMED = ("Check the game title, then click here to confirm it. Automatic "
                        "backups stay off until you confirm.")
BK_MATCH_CONFIRMED = "Confirmed. Pick another game from the list to change it."
BK_MATCH_BOX = "Choose the game Ludusavi should look up. Type part of its name to search."
BK_MATCH_WEAK = ("Check the title before confirming. NAGO found a possible match using the "
                 "folder name or a similar game title.")
BK_AUTO_NEEDS_MATCH = ("Check the game title and click the question mark next to it to "
                       "enable automatic backups.")
BK_AUTO_NEEDS_PATHS = ("Choose where this game stores its saves before enabling automatic "
                       "backups.")
BK_SHOW = "View this game’s backups, restore a version or move old backups to the Trash."
BK_PATHS_EDIT = "Edit this game's save paths."
BK_PATHS_SET = "Set this game's save paths."
BK_PATHS_LUDUSAVI = ("Ludusavi is finding this game's saves. Turn it off to set the paths "
                     "yourself.")
BK_DELETE = ("Move the selected backup to the Trash.\n\n"
             "This also moves any differential backups that depend on it.")
BK_DELETE_ALL = "Move every backup of this game to the Trash."

# ── Art ──
ART_MORE = "Browse for a file, or remove the art."


def art_remove(kind: str) -> str:
    if kind == "hero":
        return "Remove the hero image. The banner uses the cover instead."
    if kind == "icon":
        return "Remove the icon."
    return "Remove the cover and show no art."


# ── Settings ──
CHECK_UPDATES = "Check for updates"          # the button labels come from these
INSTALL_UPDATE = "Install update. Right-click to check again."            # first words: keep them first
PROTON_RESCAN = "Look for newly installed Proton versions."
CARD_SIZE = f"Default: {DEFAULTS['card_width']} px"
PLAY_BUTTON = ("Show a Play button when you hover over a game cover. If you hide the "
               "button, double-click the cover to play.")
RATING = ("Show rating stars when you hover over a game cover. Turn this off to hide the "
          "stars and keep the game name in place.")
TRAY_ON_LAUNCH = ("Hide NAGO in the system tray when a game starts.\n\n"
                  "Click the tray icon to bring it back, or enable Restore on exit.\n\n"
                  "On a desktop without a system tray, NAGO is minimized instead.")
TRAY_SHOW_ON_EXIT = ("Bring NAGO back when the last running game closes.\n\n"
                     "This works with Hide on launch. If you leave it off, click the tray "
                     "icon to reopen NAGO.")
TRAY_MENU_ICONS = "Show icons beside recent games, Show NAGO and Quit in the tray menu."
TRAY_ON_CLOSE = ("Keep NAGO running in the system tray when you close the window. It will "
                 "keep tracking playtime and backing up saves.\n\n"
                 "To exit completely, choose Quit from the tray icon’s menu.\n\n"
                 "On a desktop without a system tray, closing the window quits NAGO.")
HOVER_DETAILS = ("Show the name, playtime and the dark name fade only on the card under "
                 "your mouse.")
SMOOTH_SCROLL = ("Smooth out mouse-wheel scrolling in the library.\n\n"
                 "Touchpads aren't affected: they're already smooth.")
SGDB_SHOW = "Show or hide the key"
GLOBAL_ENV = ("Set default variables for Proton and native games. You can override them for "
              "individual games.")
REMOVE_VAR = "Remove variable"
ADD_VAR = "Add variable"
ENV_MANAGED = ("NAGO sets this variable automatically and ignores values entered here. "
               "Change the corresponding prefix, Proton or install folder setting instead.")
COMET_TOOL = ("Stands in for GOG Galaxy's background service.\n\n"
              "GOG games need it for online lobbies, achievements and friends. Without "
              "it, multiplayer is LAN only.")
COMET_USER = ("Comet needs a player name to start. Games see this name, which can differ from your GOG "
              "account name.")
GOG_SIGNIN = ("You sign in on gog.com in your browser, so NAGO never sees your "
              "password. Only the login token is saved.")
GOG_OPEN = ("Sign in to GOG in your browser, then copy the full address from the address "
            "bar.\n\n"
            "For up to two minutes, NAGO checks copied text for the GOG sign-in link. It "
            "uses the code automatically and discards unrelated text. Leaving the Tools tab "
            "stops the check.")
GOG_SUBMIT = "Sign in with the pasted code"
GOG_LOGOUT = "Sign out. Removes NAGO's saved login token."
NWJS_RUNTIME = ("Select the `nw` executable from the Linux version of NW.js at nwjs.io.\n\n"
                "One runtime can run multiple RPG Maker MV/MZ games without copying files "
                "into their folders. If a game can’t find files because of differences in "
                "capitalization, switch it back to Proton.")
NWJS_PICK = "Select the file called “nw” (no extension) inside the extracted NW.js folder."
NWJS_UNSET = "Not set: RPG Maker games run through Proton."
OPTI_CHANNEL = ("Which OptiScaler NAGO downloads for games set to NAGO.\n\n"
                "Stable: the latest release.\n\n"
                "Nightly: the newest daily build. It gets fixes first and can break things.\n\n"
                "Each channel keeps its own copy. Click Install to download a missing "
                "channel. Games use the other copy until then.")
OPTI_TOOL = "Turn it on per game in Edit → Display."
ASI_TOOL = ("A separate project (ThirteenAG's), not part of OptiScaler.\n\n"
            "Only needed for games set to load OptiScaler through an ASI loader "
            "(Edit → Display → OptiScaler → Load as). NAGO puts it next to the "
            "game's exe under the name you pick, while the game runs.")
RESHADE_TOOL = ("Turn it on per game in Edit → Game.\n\n"
                "Downloads the standard and add-on versions with ReShade's default effects. "
                "Every game shares them. To add your own effects, right-click the button → "
                "Open effects folder.")
PATCHER_TOOL = ("Turn it on per game in Edit → Display.\n\n"
                "Needs the game's OptiScaler set to NAGO (Edit → Display).")
WT_FETCH = "Fetch NAGO's own Winetricks (a system one was found)"


def install(name: str) -> str:
    return f"Install {name}"


def build(ver: str) -> str:
    return f"Build {ver}"
