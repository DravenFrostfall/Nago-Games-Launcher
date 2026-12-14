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

from .theme import _current_theme, DARK_TOKENS, LIGHT_TOKENS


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
    c = {k: v[1 if light else 0] for k, v in _COLORS.items()}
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
    parent (verified on KDE Wayland via standalone test, 11-07-2026).

    Colors are read live from DARK_TOKENS/LIGHT_TOKENS at show/paint time,
    so theme switches need no extra wiring.
    """

    _MAX_W = 470  # popup max width; label wraps inside (420 at 14 px, scaled with the font)
    # A tip that is just a path (or a list of them) may grow wider, so most
    # paths sit on one line; a very long one still wraps after a "›".
    _MAX_W_PATH = 820
    # THE tooltip text size — every tooltip in the app is this widget. History:
    # 14 → 16 (May) → 14 → 15 (Nov).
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
        p.setPen(QPen(QColor("#d4d4dc" if _light else "#3d3d48"), 1))
        p.setBrush(QBrush(QColor("#ffffff" if _light else "#1f1f24")))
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
NO_LAUNCHER = ("No supported launcher found.\n\n"
               "Install Steam, Heroic or Lutris to import games from it.")
NWJS_BADGE = ("Running through the NW.js runtime instead of Proton.\n\n"
              "The Proton settings stay as a fallback: if the runtime goes missing or "
              "you turn it off, the game runs through Proton with its prefix as usual.\n\n"
              "Turn it on or off in Edit → Game → NW.js runtime.")
USE_NWJS = ("Runs this RPG Maker MV/MZ game on the Linux NW.js runtime instead of "
            "Proton. No Wine prefix, and much faster.\n\n"
            "If the runtime goes missing or you turn this off, the game simply runs "
            "through Proton again. Nothing to fix.\n\n"
            "Set the runtime in Settings → Tools. MangoHud doesn't work with it.\n\n"
            "About one game in five breaks on upper/lower case in file names. Turn "
            "this off if you get a black screen or \"Failed to load: img/...\".")
STORE_URL = ("Link to the game's store page.\n\n"
             "Adds \"Open Store Page\" to the game's right-click menu.")
PREFIX_SCALE = ("Makes programs NAGO runs in a prefix match your screen, so they "
                "aren't tiny.\n\n"
                "Text: Windows fonts the prefix lacks show as Arial (or Inter if "
                "there's no Arial), smoothed, instead of a blocky serif.\n\n"
                "Applies to: Run in prefix, installers and Utilities. Games are never "
                "scaled, and neither is winecfg.\n\n"
                "Put back: as soon as the program closes. If NAGO crashes first, it's "
                "put back at the next start.\n\n"
                "Skipped: a prefix with its own DPI set in winecfg, or one where a "
                "game is already running.\n\n"
                "Launchers: a game started from inside a scaled launcher runs scaled "
                "too, until the launcher closes.")
INSTALLER_JP = ("Runs the installer with a Japanese locale, the same one a launch uses. "
                "Also saved as the game's launch locale.\n\n"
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
WINETRICKS_NEEDS = ("Winetricks needs GE-Proton, UMU-Proton or another Proton with "
                    "protonfixes.\n\n"
                    "Valve's own Proton (Experimental, 9.0, Hotfix) can't run it. Pick a "
                    "different Proton to use this.")
RUN_IN_PREFIX = ("Run a program inside this game's Wine prefix.\n\n"
                 "Use it to install extra software the game needs, like Ubisoft Connect.")
STOP_INSTALLER = "Force-close this installer."
STOP_RUN = "Force-close this program."
WINE_ONLY_PROTON = "Not available with System Wine. This only works with Proton."
GSTREAMER = ("Plays the game's videos through GStreamer instead of the default player.\n\n"
             "Try it when videos worked in Proton 9 but broke in Proton 10 or newer.\n\n"
             "Only Proton-CachyOS supports this. Sets `PROTON_MEDIA_FORCE_GST=1`.")
WINED3D = ("Runs DirectX 10 and 11 through Wine's own OpenGL renderer instead of "
           "Vulkan (DXVK).\n\n"
           "Try it when a game crashes or shows a black screen.\n\n"
           "Sets `PROTON_USE_WINED3D=1`.")
LEGACY_DX = ("Runs old Direct3D 7, Direct3D 8 and DirectDraw games through Vulkan "
             "(DXVK, D7VK).\n\n"
             "Try it on older games that stutter or draw wrong. Needs GE-Proton or "
             "Proton Wineland.")
WOW64 = ("Runs 32-bit games through Wine's newer wow64 mode.\n\n"
         "Sets `PROTON_USE_WOW64=1`.")
WAYLAND = ("Runs the game as a native Wayland window instead of through XWayland.\n\n"
           "Sets `PROTON_ENABLE_WAYLAND=1`.")
WAYLAND_UPSCALER = ("Off while AI upscaling is on.\n\n"
                    "The upscaler needs the game on XWayland (`PROTON_ENABLE_WAYLAND=0`) "
                    "to capture its window.")
WAYLAND_FORCED_BY_HDR = ("On because HDR is on.\n\n"
                         "HDR without Gamescope needs native Wayland "
                         "(`PROTON_ENABLE_WAYLAND=1`). Turn on Gamescope or turn off HDR "
                         "to change this.")
JP_LOCALE = ("Runs the game with a Japanese locale, for Japanese games that show "
             "garbled text or won't start.\n\n"
             "Also used by Run in prefix, as set here, saved or not.\n\n"
             "Sets `LANG=ja_JP.UTF-8`, `HOST_LC_ALL=ja_JP.UTF-8` and `LANGUAGE=ja_JP`.")
NO_ESYNC = ("Turns off esync. Try it if the game hangs or crashes on launch.\n\n"
            "Works on GE-Proton and Proton-CachyOS. Valve's Proton 11 ignores it, so "
            "leaving it on never hurts.\n\n"
            "Sets `PROTON_NO_ESYNC=1`.")
NO_FSYNC = ("Turns off fsync. Try it if turning off esync alone doesn't fix hangs.\n\n"
            "Sets `PROTON_NO_FSYNC=1`.")
NO_NTSYNC = ("Turns off ntsync.\n\n"
             "GE-Proton versions disagree on the variable's name (10-9 reads one, 10-10 "
             "and newer the other), so NAGO sets both. Proton-CachyOS has no ntsync "
             "switch, so this does nothing there.\n\n"
             "Sets `PROTON_NO_NTSYNC=1` and `PROTON_USE_NTSYNC=0`.")


def prefix_own(util: str) -> str:
    return f"This {util}'s own prefix. You can delete it from its right-click menu."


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
HDR = ("Turns on HDR for your monitors while the game runs, and back to SDR when it "
       "closes.\n\n"
       "Uses `kscreen-doctor` on KDE Plasma, or `gdctl` on GNOME 48 or newer. Without "
       "either, this does nothing.\n\n"
       "Works for every game type, Steam too, since it switches the monitor itself. "
       "For Proton and GOG games it also sets `PROTON_ENABLE_WAYLAND=1` and "
       "`PROTON_ENABLE_HDR=1`, so the game sends HDR.")
HDR_STEAM = ("Switches the monitor to HDR while the game runs, and adds the HDR "
             "variables to the Steam launch line below.\n\n"
             "Uses `kscreen-doctor` on KDE Plasma, or `gdctl` on GNOME 48 or newer.")
HDR_UPSCALER = ("Off while AI upscaling is on.\n\n"
                "HDR needs native Wayland (`PROTON_ENABLE_WAYLAND=1`), but the upscaler "
                "needs XWayland.")
GAMESCOPE = ("Runs the game inside Gamescope, at your main screen's resolution.\n\n"
             "With HDR on too, it adds `--hdr-enabled` and `DXVK_HDR=1`.\n\n"
             "Not used for Steam games. Needs Gamescope installed.")
GAMESCOPE_MISSING = ("Gamescope isn't installed.\n\n"
                     "Install it with `sudo dnf install gamescope`, then reopen this "
                     "window.")
GAMESCOPE_UPSCALER = ("Off while AI upscaling is on.\n\n"
                      "Gamescope draws the game in its own window, so the upscaler can't "
                      "capture it.")
MANGOHUD = ("Shows the MangoHud overlay (frame rate, temperatures) in this game.\n\n"
            "Overrides any `MANGOHUD` value in the global or per-game environment "
            "variables. When off, those apply as usual.\n\n"
            "Needs MangoHud installed.")
MANGOHUD_MISSING = ("MangoHud isn't installed.\n\n"
                    "Install it with `sudo dnf install mangohud`, then reopen this window.")
FPS_LIMIT = ("Caps the frame rate for this game, through MangoHud.\n\n"
             "In game, Shift+F1 steps through the `fps_limit` list in your MangoHud "
             "config, then 240. Your MangoHud.conf isn't changed.\n\n"
             "Works with the MangoHud switch off too: the cap applies and the overlay "
             "stays hidden (Right Shift+F12 shows it).")
NWJS_NO_MANGOHUD = ("Not available with the NW.js runtime: MangoHud makes NW.js hang "
                    "on launch.\n\n"
                    "Turn off \"Run through the NW.js runtime\" to use it. Your setting "
                    "here is kept.")
FSR4 = ("Upgrades games with FSR 3.1 or newer to FSR 4, the newest version your "
        "Proton has.\n\n"
        "To pin a version, add `PROTON_FSR4_UPGRADE=4.0.0` to the environment "
        "variables.\n\n"
        "Needs GE-Proton or Proton-CachyOS.")
OPTISCALER = ("Replaces the game's upscaler (DLSS, XeSS, FSR) with OptiScaler's.\n\n"
              "NAGO puts it next to the game's exe while the game runs and takes it out "
              "after, so store launchers (Rockstar, EA, Ubisoft...) never load it. Works "
              "with any Proton.\n\n"
              "In game, press Insert for its menu. Your changes there are kept for this "
              "game.\n\n"
              "Install or update it in Settings → Tools. Pair it with FSR4 Upgrade to "
              "get FSR 4 through OptiScaler.")
OPTI_METHOD = ("How OptiScaler gets loaded.\n\n"
               "As a DLL: under one of its DLL names.\n\n"
               "ASI loader: an ASI loader under that name loads "
               "OptiScaler.asi.\n\n"
               "Each game only works with some names. The game's page on the OptiScaler "
               "wiki lists which.")
OPTI_AS_DLL = ("OptiScaler goes next to the game's exe under this name.\n\n"
               "Use the name the game's OptiScaler wiki page gives.")
OPTI_AS_ASI = ("Loads OptiScaler.asi through an ASI loader with this name.\n\n"
               "Auto: uses an ASI loader the game already has (ScriptHook, a mod "
               "loader...), otherwise adds NAGO's under the first free name.")
OPTIPATCHER = ("An OptiScaler plugin that unlocks DLSS and frame generation in "
               "supported games without faking your GPU. Faster, with fewer crashes.\n\n"
               "Only for games on its support list. A game update can break it.")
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
UPSCALE_MODEL = ("The upscaling model, from fastest to best looking: veryfast, faster, "
                 "fast (the default), then 3x12 up to 8x32.\n\n"
                 "4x24 is a good balance.")


def hdr_monitors(names: list) -> str:
    return ("HDR monitors found:\n" + "\n".join(names)) if names else "No HDR monitors found."


def upscale_crop(side: str) -> str:
    return (f"Pixels to cut from the {side} edge of the game window before upscaling.\n\n"
            "Use it when the game shows a menu bar (System, Help...) or a status bar "
            "inside its window, so it doesn't get upscaled too. Wine's menu bar is "
            "usually about 20.\n\n"
            "Find the value by trial. Empty means no crop.")


# ── Launch page ──
LAUNCH_ARGS = ("Extra command-line options passed to the game's exe.\n\n"
               "Not used for Steam games: Steam handles their launch options.")
ENV_VARS = ("Environment variables for this game, like `DXVK_HUD=fps`.\n\n"
            "Handy for DXVK and VKD3D tuning, Proton options, MangoHud or FSR. Put "
            "quotes around values with spaces.")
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


ADD_OVERRIDES = ("Adds them to `WINEDLLOVERRIDES` as `n,b`: the game folder's copy "
                 "first, Wine's own if that fails.")
GAME_USES = "Seen while the game ran. In colour: from the last run."
GAME_USES_DX7 = ("2D DirectDraw, or Direct3D 3 to 7.\n\n"
                 "Run the game once with Legacy DirectX on to find out which.")
GAME_USES_DD2D = "Legacy DirectX doesn't help 2D games."
SHADERS_CLOSE_GAME = "Close the game first."
SHADER_CACHE_PER_GAME = ("Games build shaders (the code that draws their effects) the first "
                         "time they need them, which stutters, then keep them in a cache so "
                         "the next launch is smooth.\n\n"
                         "Off: every game shares one cache, 1 GB by default. Big games fill it "
                         "and push each other's shaders out, so they get built again, with "
                         "longer loads and stutter.\n\n"
                         "On: each game keeps its own cache. You can see its size and clear it "
                         "in Edit Game → Launch.\n\n"
                         "Folder: ~/.cache/nago-launcher/shadercache, one subfolder per "
                         "game.\n\n"
                         "If you've raised `MESA_SHADER_CACHE_MAX_SIZE`, you can leave this off.")
SHADERS_CLEAR = ("Deletes this game's shader cache.\n\n"
                 "Shaders get built again on the next launch, so expect some stutter at "
                 "first.")
COMET = ("Turns on GOG's online features, like lobbies, achievements, stats, "
         "leaderboards and friends.\n\n"
         "GOG games expect GOG Galaxy's background service. comet is an open-source "
         "stand-in for it. Without it, multiplayer is LAN only and achievements "
         "aren't recorded.\n\n"
         "NAGO starts comet right before the game, and it closes itself after.\n\n"
         "Needs comet and a GOG sign-in, both in Settings → Tools. Without them the "
         "game still runs, just without the online features.")

# ── Steam launch options ──
ST_GAMESCOPE = ("Runs the game inside Gamescope.\n\n"
                "Adds `gamescope -W <w> -H <h> -r <hz> -f -- %command%`.")
ST_GS_W = "Output width, in pixels (`gamescope -W`)."
ST_GS_H = "Output height, in pixels (`gamescope -H`)."
ST_GS_R = "Refresh rate, in Hz (`gamescope -r`)."
ST_MANGOHUD = "Shows the MangoHud overlay.\n\nAdds `MANGOHUD=1`."
ST_NO_ESYNC = ("Turns off esync. Try it if the game hangs or crashes.\n\n"
               "Adds `PROTON_NO_ESYNC=1`.")
ST_NO_FSYNC = ("Turns off fsync. Try it if turning off esync alone doesn't help.\n\n"
               "Adds `PROTON_NO_FSYNC=1`.")
ST_WOW64 = ("Runs 32-bit games through Wine's newer wow64 mode.\n\n"
            "Adds `PROTON_USE_WOW64=1`.")
ST_FPS = ("Starting frame-rate cap. Shift+F1 still steps through the `fps_limit` list "
          "in your MangoHud.conf, then 240.\n\n"
          "Needs MangoHud on, since this does nothing by itself.\n\n"
          "Adds `MANGOHUD_CONFIG=read_cfg,fps_limit=...`. The `read_cfg` part keeps "
          "your own MangoHud config in use instead of replacing it.")
ST_JP = ("Runs the game with a Japanese locale, for Japanese games that show garbled "
         "text.\n\n"
         "Adds `HOST_LC_ALL=ja_JP.UTF-8` and `LANG=ja_JP.UTF-8`. Proton needs "
         "`HOST_LC_ALL`: it starts Wine with `LC_ALL=C`, which ignores a plain "
         "`LANG`.\n\n"
         "Your system needs the ja_JP.UTF-8 locale installed.")
ST_OPTI = ("Which DLL name Proton gives OptiScaler.\n\n"
           "OptiScaler replaces the game's upscaler (DLSS, XeSS, FSR), and downloads "
           "DLSS and XeSS into the prefix (about 300 MB).\n\n"
           "Auto: Proton's default, `dxgi.dll`. Start here.\n\n"
           "A name: only if the game ships its own `dxgi.dll`. That one would load "
           "instead, and OptiScaler would never start.\n\n"
           "NAGO can't check this for you, since a Steam game has no prefix NAGO can read. If "
           "your Proton build doesn't have that name, it fails without a message.")
ST_ENV = ("Extra `VAR=value` pairs, separated by spaces.\n\n"
          "They go after the generated ones, so if a variable is in both, yours wins.")
ST_ARGS = "Passed to the game, after `%command%`."
ST_OUTPUT = ("Paste this line into Steam: right-click the game, then Properties → "
             "General → Launch Options.")
ST_COPY = "Copy the line"
ST_COPIED = "Copied!"

# ── Save backups ──
BK_FILES_ONLY = "Backs up save files only. Saves kept in the registry aren't covered yet."
BK_STEAM_CLOUD = "Steam Cloud may already cover this, but a local copy never hurts."
BK_LINUX = "Backs up save files found in your Linux home folder."
BK_LUDUSAVI = ("On: Ludusavi finds the saves, with your own paths as a fallback.\n\n"
               "Off: skips Ludusavi and uses your own save paths.")
BK_AUTO = "Backs up the saves when the game closes, without asking."
BK_MATCH_UNCONFIRMED = ("Not confirmed. Click if this is the right game.\n\n"
                        "Back up on exit stays off until you do.")
BK_MATCH_CONFIRMED = "Confirmed. Pick another game from the list to change it."
BK_MATCH_BOX = "The game Ludusavi backs up for this entry. Pick another from the list, or type its name to search."
BK_MATCH_WEAK = "Weak match (found by folder name or a loose name search). Check it."
BK_AUTO_NEEDS_MATCH = "Confirm the Ludusavi match first (the ? next to it)."
BK_AUTO_NEEDS_PATHS = "Set save paths first."
BK_SHOW = "Lists this game's backups. Restore one, or move old ones to the Trash."
BK_PATHS_EDIT = "Edit this game's save paths."
BK_PATHS_SET = "Set this game's save paths."
BK_PATHS_LUDUSAVI = ("Ludusavi is finding this game's saves. Turn it off to set the paths "
                     "yourself.")
BK_DELETE = ("Move the selected backup to the Trash.\n\n"
             "Backups built on top of it (differential ones) go with it.")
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
INSTALL_UPDATE = "Install update"            # first words: keep them first
PROTON_RESCAN = "Look for newly installed Proton versions."
CARD_SIZE = "Default: 180 px"
PLAY_BUTTON = ("Shows a play button on a game's cover when you hover it. Click it to "
               "start the game.\n\n"
               "Off: no button. Double-click the cover to play.")
RATING = ("Shows a row of stars on a game's cover when you hover it, so you can rate "
          "it.\n\n"
          "Off: no stars, and the name stays put instead of sliding up to make room.")
TRAY_ON_LAUNCH = ("When a game starts, NAGO hides itself in the system tray, out of "
                  "your way.\n\n"
                  "Click the tray icon to bring it back, or turn on Restore on exit.")
TRAY_SHOW_ON_EXIT = ("Brings NAGO back from the tray when you close the game it hid "
                     "for (with several games running, when the last one closes).\n\n"
                     "Only does something with Hide on launch on. Off: NAGO stays in the "
                     "tray until you click its icon.")
TRAY_ON_CLOSE = ("Closing NAGO's window hides it in the system tray instead of "
                 "quitting, so it keeps tracking playtime and backing up saves of "
                 "running games.\n\n"
                 "To really quit, use Quit in the tray icon's menu.")
HOVER_DETAILS = ("Show the name, playtime and the dark name fade only on the card under "
                 "your mouse.")
SMOOTH_SCROLL = ("Smooth out mouse-wheel scrolling in the library.\n\n"
                 "Touchpads aren't affected: they're already smooth.")
SGDB_SHOW = "Show or hide the key"
GLOBAL_ENV = ("Used for every Proton and native game.\n\n"
              "A game's own variables override these.")
REMOVE_VAR = "Remove variable"
ADD_VAR = "Add variable"
ENV_MANAGED = ("NAGO sets this variable itself, from your prefix, Proton and install "
               "folder settings, so a value here is ignored.\n\n"
               "Change the matching setting instead.")
COMET_TOOL = ("Stands in for GOG Galaxy's background service.\n\n"
              "GOG games need it for online lobbies, achievements and friends. Without "
              "it, multiplayer is LAN only.")
COMET_USER = ("The name comet shows to games. It isn't checked against your GOG "
              "account: anything works.")
GOG_SIGNIN = ("You sign in on gog.com in your browser, so NAGO never sees your "
              "password. Only the login token is saved.")
GOG_OPEN = ("Opens GOG's login page in your browser.\n\n"
            "After signing in, copy the address from the address bar. NAGO watches the "
            "clipboard for 2 minutes and picks up the code by itself.\n\n"
            "Only GOG login addresses are read. Nothing else is read or kept.")
GOG_SUBMIT = "Sign in with the pasted code"
GOG_LOGOUT = "Sign out. Removes NAGO's saved login token."
NWJS_RUNTIME = ("The `nw` program from a Linux NW.js download (nwjs.io).\n\n"
                "RPG Maker MV/MZ games are NW.js apps, so even Windows-only ones can run "
                "natively with it: faster, and no Wine prefix. When you pick a game's "
                "exe, NAGO checks for this and offers the choice.\n\n"
                "One runtime serves every game, and nothing is copied into game "
                "folders. About one game in five still breaks on upper/lower case in "
                "file names: switch that game back to Proton.")
NWJS_PICK = "Select the file called “nw” (no extension) inside the extracted NW.js folder."
NWJS_UNSET = "Not set: RPG Maker games run through Proton."
OPTI_MANAGER = ("Who provides OptiScaler for your games.\n\n"
                "By NAGO: NAGO drops its own copy next to the game's exe while the game "
                "runs, so only the game loads it, never its launcher. Every DLL name "
                "works, plus ASI mode, OptiPatcher and a saved ini per game.\n\n"
                "By Proton: the Proton build downloads its own copy into the prefix. "
                "Needs GE-Proton 11 or newer, or Proton-CachyOS. Every program in the "
                "prefix loads it, launchers too, and only dxgi, d3d12, dbghelp or winmm "
                "work.\n\n"
                "If NAGO's copy isn't installed yet, games use Proton's.")
OPTI_TOOL = "Turn it on per game in Edit → Display."
ASI_TOOL = ("A separate project (ThirteenAG's), not part of OptiScaler.\n\n"
            "Only needed for games set to load OptiScaler through an ASI loader "
            "(Edit → Display → OptiScaler → Load as). NAGO puts it next to the "
            "game's exe under the name you pick, while the game runs.")
PATCHER_TOOL = ("Turn it on per game in Edit → Display.\n\n"
                "Needs OptiScaler set to By NAGO.")
WT_FETCH = "Fetch NAGO's own Winetricks (a system one was found)"


def install(name: str) -> str:
    return f"Install {name}"


def update(name: str) -> str:
    return f"Update {name}"


def build(ver: str) -> str:
    return f"Build {ver}"
