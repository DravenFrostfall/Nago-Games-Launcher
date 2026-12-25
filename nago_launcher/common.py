"""Shared basics: lazy imports, network helpers, crash guard, app name/version/build, and the NAGO data paths."""

import os
import sys
import threading
from pathlib import Path


# ── Lazy imports (heavy, not needed at startup) ────────────────────────────────
def _requests():
    import requests as _r
    return _r

_IMG_SESSION = None
_IMG_SESSION_LOCK = threading.Lock()

def _img_session():
    """One shared keep-alive session for image downloads (cover/hero thumbs).

    A fresh requests.get() opens a new TCP+TLS connection per image; a picker
    full of thumbnails then hits the image host with dozens of handshakes in a
    burst, which some hosts answer by dropping connections. A pooled session
    reuses a handful of connections instead."""
    global _IMG_SESSION
    with _IMG_SESSION_LOCK:
        if _IMG_SESSION is None:
            r = _requests()
            s = r.Session()
            ad = r.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8)
            s.mount("https://", ad)
            s.mount("http://", ad)
            s.headers["User-Agent"] = f"NAGO-Launcher/{VERSION}"
            _IMG_SESSION = s
        return _IMG_SESSION

_IPV4_ONLY = False

def _force_ipv4(reason: str = ""):
    """Switch urllib3 (and so requests) to IPv4-only for the rest of the run.

    Called when a connection fails with ENETUNREACH (errno 101): the machine
    has an IPv6 address but no IPv6 route, so every v6 attempt is dead weight
    and its error masks whatever really happened on v4. Process-wide, once."""
    from .logs import _NAGOLog  # late import: logs imports this module
    global _IPV4_ONLY
    if _IPV4_ONLY:
        return False
    try:
        import urllib3.util.connection as _uc
        _uc.HAS_IPV6 = False
        _IPV4_ONLY = True
        _NAGOLog.session(f"[net] IPv6 unreachable{(' (' + reason + ')') if reason else ''} — "
                         f"using IPv4 only for this session")
        return True
    except Exception:
        return False

def _is_net_unreachable(exc) -> bool:
    e = exc
    for _ in range(6):
        if e is None:
            break
        if getattr(e, "errno", None) == 101 or "Errno 101" in str(e):
            return True
        e = e.__cause__ or e.__context__ or (e.args[0] if getattr(e, "args", None)
                                             and isinstance(e.args[0], BaseException) else None)
    return False

def _img_get(url: str, timeout: int = 30):
    """GET an image through the shared session; on a dead-IPv6 error flip to
    IPv4 once and retry. Raises like requests.get otherwise."""
    try:
        return _img_session().get(url, timeout=timeout)
    except Exception as e:
        if _is_net_unreachable(e) and _force_ipv4(url.split("/")[2] if "//" in url else ""):
            return _img_session().get(url, timeout=timeout)
        raise

def _pil_image():
    from PIL import Image as _img
    return _img


# ── Early crash guard ──────────────────────────────────────────────────────────
# Installed at module level so it catches NameErrors / slot exceptions even
# before main() runs.  Python 3.14 + PyQt6/SIP 13.x will SEGV if a live
# traceback frame holds a Qt wrapper reference during interpreter shutdown.
# This hook prints the exception then immediately wipes all frame references
# so SIP's cleanup_qobject never sees a dangling pointer.
def _safe_excepthook(exc_type, exc_val, exc_tb):
    import traceback as _tb
    try:
        _tb.print_exception(exc_type, exc_val, exc_tb)
    except Exception:
        pass
    # Write crash log to ~/.local/share/nago-launcher/logs/crash.log
    # before scrubbing the traceback chain — this ensures the full trace
    # is preserved even when NAGO is launched via .desktop (no terminal).
    try:
        import datetime as _dt
        # Self-contained XDG resolution: this hook can fire during import, before
        # the module-level XDG_DATA constant exists, so we compute it inline.
        _xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        _logs_dir = Path(_xdg) / "nago-launcher" / "logs"
        _logs_dir.mkdir(parents=True, exist_ok=True)
        _crash_path = _logs_dir / "crash.log"
        with open(_crash_path, "a", encoding="utf-8") as _f:
            _f.write(f"\n{'=' * 64}\n")
            _f.write(f"CRASH  {_fmt_stamp(_dt.datetime.now())}\n")
            _f.write(f"{'=' * 64}\n")
            _tb.print_exception(exc_type, exc_val, exc_tb, file=_f)
            _f.write(f"{'=' * 64}\n")
    except Exception:
        pass
    finally:
        try:
            exc_val.args = ()
        except Exception:
            pass
        # Walk the entire exception chain and clear __traceback__ on each link
        # so no frame objects survive to hold Qt wrapper refs.
        _ex = exc_val
        while _ex is not None:
            try:
                _ex.__traceback__ = None
            except Exception:
                pass
            _next = getattr(_ex, "__context__", None) or getattr(_ex, "__cause__", None)
            if _next is _ex:
                break
            _ex = _next
        del exc_tb, exc_val, exc_type
sys.excepthook = _safe_excepthook


# ── Constants ──────────────────────────────────────────────────────────────────
APP_NAME = "NAGO"
VERSION  = "1.1.0"
# Smallest text NAGO may draw, anywhere (owner's rule, see AGENTS.md).
# tests/test_text_floor.py fails on any literal size below it.
MIN_TEXT_PX = 13

BUILD    = "25-12-2026 22:04"

def build_display(build: str = None) -> str:
    """BUILD for people: "08-11-2026 07:40" → "08 Nov 2026 07:40". The month
    names are fixed English abbreviations, not strftime's %b, so the label
    doesn't change with the system locale. BUILD itself keeps its
    DD-MM-YYYY HH:MM form; anything unparseable is shown as-is."""
    build = BUILD if build is None else build
    try:
        d, mo, rest = build.split("-", 2)
        name = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[int(mo) - 1]
        return f"{d} {name} {rest}"
    except (ValueError, IndexError):
        return build


# What NAGO calls the non-game programs in the sidebar list (mod managers,
# trainers, editors…). Every label, title, menu and message reads from these
# two, so renaming the list is a two-line change. Internal names (DB column
# is_tool, entity "tool") stay as they are.
UTIL_NOUN        = "Utility"
UTIL_NOUN_PLURAL = "Utilities"
_util   = UTIL_NOUN.lower()
_utils  = UTIL_NOUN_PLURAL.lower()


# Locale-safe date helpers — always English month abbreviations regardless of system locale.
_MONTH_ABBR = ("Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec")

def _fmt_stamp(dt) -> str:
    """Return 'DD-Mon-YYYY HH:MM:SS' e.g. '04-Jun-2026 18:23:45'."""
    return f"{dt.day:02d}-{_MONTH_ABBR[dt.month-1]}-{dt.year} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"

def _fmt_stamp_short(dt) -> str:
    """Return 'DD-Mon-YYYY HH:MM' e.g. '04-Jun-2026 18:23'."""
    return f"{dt.day:02d}-{_MONTH_ABBR[dt.month-1]}-{dt.year} {dt.hour:02d}:{dt.minute:02d}"


# Honor $XDG_DATA_HOME (XDG Base Directory spec) so users who relocate their
# data dir don't end up with a second library in the wrong place. Falls back to
# the spec's default (~/.local/share) when the variable is unset — the common case.
XDG_DATA       = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
NAGO_HOME      = XDG_DATA / "nago-launcher"
# Finished card covers (scaled, rounded, scrim baked), one small PNG each, so
# a start can paint covers straight away instead of decoding every full-size
# cover again. A cache by the XDG spec: safe to delete, rebuilt on demand.
THUMB_CACHE    = (Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
                  / "nago-launcher" / "thumbs")
DB_PATH        = NAGO_HOME / "games.db"
CFG_PATH       = NAGO_HOME / "config.json"
ART_PATH       = NAGO_HOME / "covers"
# Icons kept for History after a game is removed: with the rest of the art.
HISTORY_ICONS  = ART_PATH / "history"
HISTORY_ICONS_OLD = NAGO_HOME / "history_icons"     # before 10-12-2026; moved at start
PREFIXES_PATH  = NAGO_HOME / "prefixes"
TOOLS_HOME        = NAGO_HOME / "tools"
WINETRICKS_BIN    = TOOLS_HOME / "winetricks"
WINETRICKS_URL    = "https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks"
UMU_HOME       = TOOLS_HOME / "umu"
UMU_BIN        = UMU_HOME / "umu-run"
# Ludusavi save-backup tool — fully self-contained inside NAGO's tools dir.
# The binary lives in LUDUSAVI_HOME; every NAGO call passes --config LUDUSAVI_CONFIG_DIR
# so Ludusavi reads/writes its config + manifest there and never touches ~/.config/ludusavi.
LUDUSAVI_HOME       = TOOLS_HOME / "ludusavi"
LUDUSAVI_BIN        = LUDUSAVI_HOME / "ludusavi"
LUDUSAVI_CONFIG_DIR     = LUDUSAVI_HOME / "config"      # --config target dir
# All save backups live under one root so they're not scattered across the tree.
#   gamesaves/ludusavi/        ← ludusavi backups (manual + auto)
#   gamesaves/ludusavi/_auto/  ← ludusavi auto-backups (sorts to top)
#   gamesaves/manual/          ← legacy title-based raw copies
#   gamesaves/games/<key>/     ← manual, auto and custom (Custom paths), then <game name>/
NAGO_SAVE_BACKUPS       = NAGO_HOME / "gamesaves"          # single root for everything
LUDUSAVI_BACKUPS        = NAGO_SAVE_BACKUPS / "ludusavi"   # default ludusavi destination
LUDUSAVI_MANUAL_BACKUPS = LUDUSAVI_BACKUPS                 # manual: same root, no --path needed
LUDUSAVI_AUTO_BACKUPS   = LUDUSAVI_BACKUPS / "_auto"       # auto: _auto/ prefix sorts to top
NAGO_MANUAL_BACKUPS     = NAGO_SAVE_BACKUPS / "manual"     # raw-copy fallback when ludusavi finds nothing

# OptiScaler — downloaded and updated by NAGO itself (not by Proton). One copy
# per release under versions/<tag>; a game gets links to it in its exe folder
# only while it runs. Per-game OptiScaler.ini and logs (OptiScaler's,
# OptiPatcher's) live in OPTISCALER_GAMES/<game id>, inside the tool's folder.
OPTISCALER_HOME  = TOOLS_HOME / "optiscaler"
OPTISCALER_GAMES = OPTISCALER_HOME / "games"
# ReShade, the same way (reshade.py). RESHADE_GAMES/<game id> holds a game's
# ReShade.ini, presets and log.
RESHADE_HOME     = TOOLS_HOME / "reshade"
RESHADE_GAMES    = RESHADE_HOME / "games"
OPTISCALER_GAMES_OLD = NAGO_HOME / "optiscaler"     # before 10-12-2026; moved at start


def _home_short(p) -> str:
    s = str(p)
    h = str(Path.home())
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


# ── Logs Page ──────────────────────────────────────────────────────────────────
def _human_size(n: int) -> str:
    """Binary units, one decimal from GB up: 950 MB, 38.2 GB, 1.1 TB."""
    for unit, div in (("TB", 1 << 40), ("GB", 1 << 30), ("MB", 1 << 20)):
        if n >= div:
            v = n / div
            return f"{v:.1f} {unit}" if unit != "MB" else f"{v:.0f} {unit}"
    return f"{n >> 10} KB"
