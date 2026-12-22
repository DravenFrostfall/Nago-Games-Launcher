"""Locating bundled assets (fonts, stylesheet, icons) and the Phosphor icon name table."""

from pathlib import Path

from .common import NAGO_HOME


# The folder holding nago.py, assets/ and this package. Assets were
# resolved next to the old single-file script, which lived here.
APP_DIR = Path(__file__).resolve().parent.parent


# ── Asset resolver ────────────────────────────────────────────────────────────
def _nago_asset(*parts: str) -> Path:
    """Resolve a NAGO asset path robustly for both installed and portable use.

    Search order:
      1. Next to the script file (portable / dev run from any directory)
      2. NAGO_HOME (~/.local/share/nago-launcher) — installed location

    Returns the first path that exists, or the script-relative path as a
    last resort so callers always get a Path back (and can report it missing).
    """
    script_path = APP_DIR.joinpath(*parts)
    if script_path.exists():
        return script_path
    home_path = NAGO_HOME.joinpath(*parts)
    if home_path.exists():
        return home_path
    # Legacy layout: icons/ used to sit BESIDE assets/ rather than inside it.
    # Callers now ask for ("assets", "icons", ...); fall back to the old
    # ("icons", ...) location so a deployment that hasn't moved its files keeps
    # rendering its logo and svgs instead of silently losing them. Shipped
    # files only — no user data is resolved through here, so there is nothing
    # to migrate, just two places to look.
    if len(parts) >= 2 and parts[0] == "assets" and parts[1] == "icons":
        legacy = parts[1:]
        for _base in (APP_DIR, NAGO_HOME):
            _p = _base.joinpath(*legacy)
            if _p.exists():
                return _p
    return script_path  # not found — return script-relative for error messages


# Bundled asset files — all live in assets/ next to nago.py (or under
# NAGO_HOME when installed): fonts, the QSS stylesheet, and icons/ (logo, svgs).
# Shipped files only. User data — covers/, prefixes/, logs/, gamesaves/,
# games.db — stays at the top level: it accumulates and must survive assets/
# being replaced wholesale on update, and covers/ in particular is referenced
# by ABSOLUTE paths in the games.cover_path column, so moving it would need a
# DB migration rather than a path change.
# Phosphor icon font — MIT License © 2023 Phosphor Icons —
# see https://github.com/phosphor-icons/core
# Bold weight (v2.1.2). Regular's ~1 px strokes smear at 16–22 px on 1x
# panels — WOLED RGWB subpixels especially — and the icons blur into each
# other; Bold doubles the stroke. Every Phosphor weight shares the same
# codepoints, so PH below is unchanged. Falls back to the old Regular file
# if Phosphor-Bold.ttf hasn't been copied into assets/ yet.
_PHOSPHOR_TTF = _nago_asset("assets", "Phosphor-Bold.ttf")
if not _PHOSPHOR_TTF.exists():
    _PHOSPHOR_TTF = _nago_asset("assets", "Phosphor.ttf")
# Phosphor Fill weight, subsetted to just the star glyphs (star, star-half).
# Separate file because in Phosphor the solid/outline distinction is a weight,
# not a codepoint — the Regular file above has no filled star. Used to paint
# the filled portion of rating stars; the Regular file paints the empty outline.
_PHOSPHOR_FILL_TTF = _nago_asset("assets", "Phosphor-Fill-stars.ttf")
LOGO_PATH     = _nago_asset("assets", "icons", "nago-logo.png")
# Inter UI font — bundled so NAGO renders identically on every machine
# instead of falling through a per-distro sans-serif stack.
# SIL OFL 1.1 © The Inter Project Authors — see licenses/Inter-OFL.txt
_INTER_REG_TTF = _nago_asset("assets", "Inter-Regular.ttf")
_INTER_MED_TTF = _nago_asset("assets", "Inter-Medium.ttf")


# Codepoints for every icon used in NAGO (Phosphor v2.1.2 — identical in
# every weight; verified Regular vs Bold for all entries)
PH = {
    # ── Save list file types ──────────────────────────────────────────────────
    "file":                     0x0E230,
    "file-text":                0x0E23A,
    "file-image":               0x0EA24,
    "file-zip":                 0x0E958,
    "gear-six":                 0x0E272,
    # ── Edit dialog sections ──────────────────────────────────────────────────
    "monitor":                  0x0E32E,
    "cpu":                      0x0E610,
    "terminal-window":          0x0EAE8,
    # ── Navigation / UI ───────────────────────────────────────────────────────
    "house":                    0x0E2C2,
    "gear":                     0x0E270,
    "palette":                  0x0E6C8,
    "package":                  0x0E390,
    "user-circle":              0x0E4C4,
    "sign-out":                 0x0E42A,
    "magnifying-glass":         0x0E30C,
    "sliders":                  0x0E432,
    "list":                     0x0E2F0,
    "app-window":               0x0E5DA,
    "globe":                    0x0E288,
    "caret-right":              0x0E13A,
    "caret-down":               0x0E136,
    "dots-three":               0x0E1FE,
    "dots-three-vertical":      0x0E208,
    "toolbox":                  0x0ECA0,
    # Settings › Tools tiles
    "rocket-launch":            0x0E3FE,
    "wine":                     0x0E6B2,
    "hexagon":                  0x0E2AE,
    "shooting-star":            0x0ECFA,
    # ── Files / Data ──────────────────────────────────────────────────────────
    "file-archive":             0x0EB2A,
    "file-plus":                0x0E236,
    "folder":                   0x0E24A,
    "folder-open":              0x0E256,
    "folder-minus":             0x0E254,   # replaces folder-x (removed in v2.1)
    "folder-plus":              0x0E258,
    "folder-simple":            0x0E25A,
    "floppy-disk":              0x0E248,
    "image":                    0x0E2CA,
    "article":                  0x0E0A8,
    "scroll":                   0x0EB7A,
    "database":                 0x0E1DE,
    "stack":                    0x0E466,
    "copy":                     0x0E1CA,
    # ── Editing ───────────────────────────────────────────────────────────────
    "pencil-simple":            0x0E3B4,
    "note-pencil":              0x0E34C,
    "paint-brush":              0x0E6F0,
    "eraser":                   0x0E21E,
    # Text-edit context menu (NAGOEditMenuFilter). Codepoints cross-checked
    # against upstream Phosphor regular — the same mapping every other entry
    # in this table uses.
    "scissors":                 0x0EAE0,
    "clipboard-text":           0x0E198,
    "selection-all":            0x0E746,
    "tag":                      0x0E478,
    "tag-chevron":              0x0E672,
    # ── Actions ───────────────────────────────────────────────────────────────
    "plus":                     0x0E3D4,
    "plus-circle":              0x0E3D6,
    "x":                        0x0E4F6,
    "x-circle":                 0x0E4F8,
    "check":                    0x0E182,
    "question":                 0x0E3E8,
    "check-circle":             0x0E184,
    "trash":                    0x0E4A6,
    "trash-simple":             0x0E4A8,
    "download":                 0x0E20A,
    "download-simple":          0x0E20C,
    "upload-simple":            0x0E4C0,
    "arrow-down":               0x0E03E,
    "arrow-up":                 0x0E08E,
    "arrow-left":               0x0E058,
    "arrows-clockwise":         0x0E094,
    "arrows-counter-clockwise": 0x0E096,
    "scan":                     0x0EBB6,
    "atom":                     0x0E5E4,
    # ── Media / Playback ──────────────────────────────────────────────────────
    "play":                     0x0E3D0,
    "play-circle":              0x0E3D2,
    "sparkle":                  0x0E6A2,
    # ── Status / Info ─────────────────────────────────────────────────────────
    "warning":                  0x0E4E0,
    "warning-circle":           0x0E4E2,
    "info":                     0x0E2CE,
    "clock":                    0x0E19A,
    "circle-notch":             0x0EB44,
    "eye":                      0x0E220,
    "eye-slash":                0x0E224,
    # ── System / Dev ──────────────────────────────────────────────────────────
    "terminal":                 0x0E47E,
    "wrench":                   0x0E5D4,
    "flask":                    0x0E79E,
    "joystick":                 0x0EA5E,
    # ── Logos ─────────────────────────────────────────────────────────────────
    "game-controller":          0x0E26E,
    "linux-logo":               0x0EB02,
    "steam-logo":               0x0EAD4,
    # ── Rating ────────────────────────────────────────────────────────────────
    # Same codepoint in Regular (outline) and Fill (solid) families — the family
    # selects the weight. star-half (0x0E70A) is also in the subset but unused:
    # partial fill is done with a clip rect, not the half glyph.
    "star":                     0x0E46A,
}
