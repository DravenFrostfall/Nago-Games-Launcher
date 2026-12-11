"""Removing entries: what to delete and how, pending wipes, and the play history archive."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, Qt
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from .common import (
    _home_short, _human_size, _MONTH_ABBR, ART_PATH, LUDUSAVI_AUTO_BACKUPS,
    LUDUSAVI_MANUAL_BACKUPS, NAGO_HOME, NAGO_MANUAL_BACKUPS, NAGO_SAVE_BACKUPS,
    PREFIXES_PATH, THUMB_CACHE, TOOLS_HOME, UMU_HOME, UTIL_NOUN, UTIL_NOUN_PLURAL,
    XDG_DATA,
)
from .logs import _NAGOLog
from .db import db_con, load_config, merge_save_config
from .gog import COMET_XDG_DATA
from .icons import ph_label
from .widgets_base import _HairLine, _NAGODialog, NAGOCheckBox
from .prefix import (
    _live_prefix_claims, _norm_prefix_path, _prefix_is_claimed,
    find_prefix_references, get_prefixes_root, is_wine_prefix, resolve_prefix,
    slugify,
)
from .tools import _game_shader_cache_dir
from .saves_ui import _ludusavi_sanitize_title
from .stores import _load_gog_title_cache, _save_gog_title_cache
from . import theme  # live settings: read as theme.NAME so changes are seen


# ── Database ───────────────────────────────────────────────────────────────────
def _migrate_umu_to_tools():
    """
    One-time migration: move ~/.local/share/nago-launcher/umu/ →
    ~/.local/share/nago-launcher/tools/umu/ so all managed tools live together.
    Safe to call every startup — no-ops if already migrated or never installed.
    """
    old_umu = NAGO_HOME / "umu"
    if old_umu.exists() and not UMU_HOME.exists():
        try:
            TOOLS_HOME.mkdir(parents=True, exist_ok=True)
            old_umu.rename(UMU_HOME)
        except Exception as e:
            print(f"[nago] umu migration failed: {e}")

def _archive_store_key(game_type: str, exe_path: str = "", gog_id: str = "") -> str:
    """Derive the store-issued identifier used to match a game to its
    playtime_archive row across delete → re-add.

    Contract: the return value is either a key that identifies EXACTLY ONE game,
    or "". Callers depend on `store_key != ''` meaning "unique", so anything
    weaker must return "" and let exe_filename + game_name do the matching.

        steam              -> exe_path (Steam games carry the AppID there)
        anything w/ gog_id -> the numeric GOG product id
        everything else    -> "" (keyed by exe_filename instead)

    `umu_store` is deliberately NOT a key: it is the store *name* ("gog", "egs",
    "none"), identical for every game from that store. It used to be written
    into store_key by the delete path, which made any two GOG-installed Proton
    games indistinguishable — and, because the re-add path derived its key
    differently (umu_store on one side, gog_id on the other), GOG lookups
    compared "gog" against a numeric id and silently matched nothing.

    Both the archive write and every archive lookup now go through this one
    function so the two sides cannot drift apart again."""
    gt  = (game_type or "").strip().lower()
    gid = (gog_id or "").strip()
    if gt == "steam":
        return (exe_path or "").strip()
    if gid:
        return gid
    return ""


# Archive columns restored on re-add, split by what they configure — the same
# runtime-vs-process test that decides Compatibility-tab visibility:
#   history  — about the game itself; always restored
#   process  — wraps whatever process runs (gamescope, MangoHud, HDR,
#              rt-upscaler, backups, hooks); always restored
#   runtime  — only meaningful to the runtime it was set for (Proton flags,
#              and launch args / env vars, which are written for one binary);
#              restored only when the runtime family is unchanged
_ARCHIVE_HISTORY_COLS = (
    "playtime_minutes", "last_session_minutes", "last_played", "rating",
)
_ARCHIVE_PROCESS_COLS = (
    "pre_launch_cmd", "post_exit_cmd", "auto_backup", "ludusavi_title",
    "gamescope_enabled", "upscale_enabled", "upscale_model", "hdr_enabled",
    "mangohud_enabled", "fps_limit", "upscale_crop",
)
_ARCHIVE_RUNTIME_COLS = (
    "launch_args", "env_vars", "fsr4_upgrade", "optiscaler_dll",
    "use_wined3d", "use_wow64", "use_wayland", "no_esync", "no_fsync",
    "no_ntsync", "legacy_mediaconv", "video_decode_mode", "vn_jp_locale",
    "legacy_dx",
)


# Legacy DirectX via Vulkan (Proton tab › Fixes). Direct3D 8 through DXVK, and
# DirectDraw / Direct3D 7 through D7VK — older games, many visual novels among
# them, where Wine's own OpenGL path stutters or draws wrong. Opt-in per game:
# both builds keep it off by default. GE-Proton and Proton Wineland read
# different names for D7VK; each is inert on the build that doesn't read it
# (checked in both launch scripts, Nov 2026).
_LEGACY_DX_ENV = {
    "PROTON_DXVK_D3D8": "1",     # both
    "PROTON_USE_D7VK": "1",      # GE-Proton
    "PROTON_D7VK_DDRAW": "1",    # Proton Wineland
}


def _runtime_family(game_type: str) -> str:
    """'proton' for proton/gog (same Wine runtime, same prefix), otherwise the
    type itself. Unknown or empty types return "" and never count as a match."""
    gt = (game_type or "").strip().lower()
    if gt in ("proton", "gog"):
        return "proton"
    if gt in ("native", "steam"):
        return gt
    return ""


# ── History & trace removal ───────────────────────────────────────────────────
# History keeps a "shell" of a game you're done with: its name, playtime and
# where it lived. Everything else NAGO knew about it is wiped when it moves
# there. Remove forgets a game outright; its window picks which on-disk
# leftovers go with it. The finders below only ever return paths NAGO itself
# created for that one entry, and every delete re-checks its target first.

_HISTORY_COLS = ("name", "game_type", "exe_path", "install_dir", "store_key",
                 "umu_store", "gog_id", "store_url", "launch_args", "env_vars",
                 "playtime_minutes", "last_session_minutes", "last_played",
                 "rating", "categories", "backup_key", "ludusavi_title",
                 "ludusavi_confirmed", "use_ludusavi", "custom_save_paths")


def _real(p) -> str:
    try:
        return os.path.realpath(os.path.expanduser(str(p)))
    except Exception:
        return str(p)


def _is_within(path: str, root: str) -> bool:
    """path is root or inside it (both already real paths)."""
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/") or root == "/"


def _protected_dirs() -> set:
    """Folders no delete may ever be, contain, or sit above — the system,
    your home and its standard folders, NAGO's own roots. Real paths."""
    home = Path.home()
    names = ("Desktop", "Documents", "Downloads", "Music", "Pictures", "Videos",
             "Public", "Templates", ".config", ".local", ".local/share",
             ".cache", ".steam", ".var", "Games", ".wine")
    out = {_real(home / n) for n in names}
    out.add(_real(home))
    for var in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME", "XDG_DESKTOP_DIR", "XDG_DOWNLOAD_DIR",
                "XDG_DOCUMENTS_DIR"):
        v = os.environ.get(var, "").strip()
        if v:
            out.add(_real(v))
    for p in (NAGO_HOME, TOOLS_HOME, PREFIXES_PATH, THUMB_CACHE.parent,
              NAGO_SAVE_BACKUPS):
        out.add(_real(p))
    try:
        out.add(_real(get_prefixes_root()))
    except Exception:
        pass
    for s in ("/", "/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/boot",
              "/var", "/opt", "/srv", "/tmp", "/root", "/proc", "/sys", "/dev",
              "/run", "/mnt", "/media", "/home", "/efi", "/snap", "/nix"):
        out.add(s)
    return out


def _unsafe_delete_target(rp: str) -> str:
    """'' when the real path rp may be deleted as far as general safety goes,
    otherwise why not. Callers add their own ownership checks on top."""
    if not rp or not os.path.isabs(rp):
        return "not an absolute path"
    if len(Path(rp).parts) < 3:
        return "top-level folder"
    try:
        if os.path.ismount(rp):
            return "it's a drive (mount point)"
    except OSError:
        return "can't be checked"
    for prot in _protected_dirs():
        if rp == prot:
            return "protected folder"
        if _is_within(prot, rp):          # rp sits above something protected
            return "it contains a protected folder"
    for sysd in ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
                 "/boot", "/efi", "/proc", "/sys", "/dev", "/run", "/var",
                 "/srv", "/root", "/snap", "/nix", "/tmp"):
        if _is_within(rp, sysd):
            return "inside a system folder"
    try:
        if os.lstat(rp).st_uid != os.getuid():
            return "owned by another user"
    except OSError:
        return "can't be checked"
    return ""


def _db_rows(exclude_id=None) -> list:
    try:
        con = db_con()
        cur = con.execute("SELECT * FROM games")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[warn] _db_rows: {e}")
        return []
    return [r for r in rows if r.get("id") != exclude_id]


def _prefix_wipe_target(game: dict) -> "Path | None":
    """This entry's own Wine prefix, when NAGO may delete it: Proton/GOG only
    (Steam's live in Steam's library and are Steam's), owned by this entry
    rather than borrowed, used by no other game or tool, and recognisably a
    prefix or inside NAGO's prefixes folder."""
    if (game.get("game_type") or "") not in ("proton", "gog"):
        return None
    if game.get("prefix_owned") is not None and not int(game.get("prefix_owned") or 0):
        return None
    try:
        pfx = resolve_prefix(game, persist=False)
    except Exception:
        return None
    rp = _norm_prefix_path(pfx)
    if not os.path.isdir(rp) or os.path.islink(str(pfx).rstrip("/")):
        return None
    parts = Path(rp).parts
    if "steamapps" in parts or "compatdata" in parts:
        return None
    gid = game.get("id")
    if find_prefix_references(str(pfx), gid):
        return None
    ids, paths = _live_prefix_claims(gid)
    if _prefix_is_claimed(rp, ids, paths):
        return None
    if _unsafe_delete_target(rp):
        return None
    # Another entry installed into this prefix (Run File in Prefix does that)
    # would lose its game files with it.
    for r in _db_rows(exclude_id=gid):
        for k in ("exe_path", "install_dir"):
            v = (r.get(k) or "").strip()
            if v and not (k == "exe_path" and r.get("game_type") == "steam") \
                    and _is_within(_real(v), rp):
                return None
    if not (is_wine_prefix(rp) or _is_within(rp, _real(get_prefixes_root()))
            or _is_within(rp, _real(PREFIXES_PATH))):
        return None
    return Path(rp)


def _install_inside(game: dict, folder) -> bool:
    """The game's own exe or folder lies inside `folder` (a prefix): GOG
    installers and Run File in Prefix install into drive_c."""
    if folder is None:
        return False
    rf = _real(folder)
    for k in ("exe_path", "install_dir"):
        v = (game.get(k) or "").strip()
        if v and (game.get("game_type") != "steam") and _is_within(_real(v), rf):
            return True
    return False


def _containing_prefix(path: str) -> str:
    """The Wine prefix a file lives in ('' if none): the nearest folder above
    it with drive_c and system.reg."""
    if not path:
        return ""
    p = Path(_real(path)).parent
    while len(p.parts) > 2:
        if is_wine_prefix(p):
            return str(p)
        p = p.parent
    return ""


def _shader_cache_target(game: dict) -> "Path | None":
    gid = game.get("id")
    if not gid:
        return None
    d = _game_shader_cache_dir(gid)
    return d if d.is_dir() else None


def _game_backup_dirs(game: dict, others: "list | None" = None) -> list:
    """Save backups NAGO made for this game (its own per-game folder, the old
    shared ludusavi manual and auto folders, raw copies), skipping any folder another entry's name or title maps to."""
    title = (game.get("ludusavi_title") or game.get("name") or "").strip()
    name = (game.get("name") or "").strip()
    cands = []
    if title:
        t = _ludusavi_sanitize_title(title)
        cands += [LUDUSAVI_MANUAL_BACKUPS / t, LUDUSAVI_AUTO_BACKUPS / t]
    if name:
        n = _ludusavi_sanitize_title(name)
        cands += [NAGO_MANUAL_BACKUPS / n, NAGO_MANUAL_BACKUPS / (n + ".old"),
                  NAGO_MANUAL_BACKUPS / (n + ".staging")]
    if others is None:
        others = _db_rows(exclude_id=game.get("id"))
    taken = set()
    for r in others:
        for v in ((r.get("ludusavi_title") or r.get("name") or "").strip(),
                  (r.get("name") or "").strip()):
            if v:
                taken.add(_ludusavi_sanitize_title(v))
    out, seen = [], set()
    # The rewrite's per-game folder (backup_engine.backup_root): this game's
    # alone, so no name clash to check.
    own = NAGO_SAVE_BACKUPS / "games" / str(game.get("backup_key") or game.get("id") or "")
    if (game.get("backup_key") or game.get("id")) and own.is_dir() and not own.is_symlink():
        out.append(own)
        seen.add(str(own))
    for c in cands:
        base = c.name[:-4] if c.name.endswith(".old") else (
            c.name[:-8] if c.name.endswith(".staging") else c.name)
        if base in taken or str(c) in seen:
            continue
        seen.add(str(c))
        if c.is_dir() and not c.is_symlink():
            out.append(c)
    return out


def _comet_gameplay_dirs(game: dict, others: "list | None" = None) -> list:
    """comet's achievements/stats cache for a GOG game:
    <comet data>/comet/gameplay/<clientId>, clientId read from the game's
    goggame-<id>.info. Skipped when another entry is the same GOG product."""
    if not (game.get("gog_id") or game.get("game_type") == "gog"):
        return []
    root = (game.get("install_dir") or "").strip()
    if not root:
        exe = (game.get("exe_path") or "").strip()
        root = str(Path(exe).parent) if exe else ""
    if not root or not os.path.isdir(root):
        return []
    gog_id = (game.get("gog_id") or "").strip()
    if others is None:
        others = _db_rows(exclude_id=game.get("id"))
    if gog_id and any((r.get("gog_id") or "").strip() == gog_id for r in others):
        return []
    out = []
    try:
        for info in Path(root).glob("goggame-*.info"):
            try:
                cid = str(json.loads(info.read_text(errors="replace")).get("clientId") or "").strip()
            except Exception:
                continue
            if cid and re.fullmatch(r"[0-9A-Za-z_-]+", cid):
                d = COMET_XDG_DATA / "comet" / "gameplay" / cid
                if d.is_dir() and d not in out:
                    out.append(d)
    except OSError:
        pass
    return out


def _install_delete_target(game: dict, others: "list | None" = None) -> "tuple":
    """(Path, '') when this entry's game folder may be deleted, else
    (None, reason). Only the folder set as the game's root, and only when it
    really is that game's folder: it exists, isn't a link, holds the game's
    own exe, sits inside no system or personal folder's place, and holds no
    other entry's files, prefix or Steam library. Steam games are never
    eligible — uninstalling them is Steam's job."""
    if (game.get("game_type") or "") == "steam":
        return None, "Steam handles its own installs"
    raw = (game.get("install_dir") or "").strip()
    if not raw:
        return None, "No game folder set"
    p = os.path.expanduser(raw)
    if not os.path.isabs(p):
        return None, "Game folder isn't a full path"
    if os.path.islink(p.rstrip("/")):
        return None, "Game folder is a link"
    if not os.path.isdir(p):
        return None, "Game folder doesn't exist"
    rp = _real(p)
    why = _unsafe_delete_target(rp)
    if why:
        return None, f"Refused: {why}"
    exe = (game.get("exe_path") or "").strip()
    if not exe or not _is_within(_real(exe), rp) or _real(exe) == rp:
        return None, "Refused: the game's exe isn't inside it"
    if "steamapps" in Path(rp).parts:
        return None, "Refused: inside a Steam library"
    try:
        if (Path(rp) / "steamapps").exists():
            return None, "Refused: holds a Steam library"
    except OSError:
        return None, "Refused: can't be checked"
    if others is None:
        others = _db_rows(exclude_id=game.get("id"))
    for r in others:
        for k in ("exe_path", "install_dir", "prefix_path"):
            v = (r.get(k) or "").strip()
            if not v or (k == "exe_path" and r.get("game_type") == "steam"):
                continue
            rv = _real(v)
            if _is_within(rv, rp):
                return None, f"Refused: holds files of {r.get('name') or 'another entry'}"
            if k == "install_dir" and _is_within(rp, rv):
                return None, f"Refused: inside {r.get('name') or 'another entry'}'s folder"
    # Stored prefix paths (custom locations) are checked above. An entry with
    # none uses <prefixes folder>/<slug>@<id>, covered by this check:
    for prot in (NAGO_HOME, get_prefixes_root()):
        if _is_within(_real(prot), rp):
            return None, "Refused: holds NAGO's own files"
    return Path(rp), ""


def _can_trash(path) -> bool:
    """Whether `path` can go to the desktop trash rather than being deleted:
    same drive as the home trash, or a drive whose top folder holds (or can
    hold) a .Trash-<uid> folder — the freedesktop.org trash spec's two homes."""
    try:
        rp = _real(path)
        home_trash = XDG_DATA / "Trash"
        ref = home_trash if home_trash.exists() else XDG_DATA
        if os.stat(rp).st_dev == os.stat(ref).st_dev:
            return True
        top = rp
        while not os.path.ismount(top):
            top = os.path.dirname(top)
        tdir = os.path.join(top, f".Trash-{os.getuid()}")
        if os.path.isdir(tdir):
            return os.access(tdir, os.W_OK)
        return os.access(top, os.W_OK)
    except Exception:
        return False


def _move_to_trash(path) -> bool:
    """Trash `path`; True on success. Never falls back to deleting."""
    p = str(path)
    gio = shutil.which("gio")
    if gio:
        try:
            r = subprocess.run([gio, "trash", p], capture_output=True,
                               text=True, timeout=600)
            if r.returncode == 0 and not os.path.lexists(p):
                return True
            _NAGOLog.session(f"[trash] gio trash failed ({r.returncode}): {r.stderr.strip()}")
        except Exception as e:
            _NAGOLog.session(f"[trash] gio trash raised: {e}")
    try:
        from PyQt6.QtCore import QFile
        r = QFile.moveToTrash(p)
        if (r[0] if isinstance(r, tuple) else bool(r)) and not os.path.lexists(p):
            return True
    except Exception as e:
        _NAGOLog.session(f"[trash] Qt trash raised: {e}")
    return False


def _dir_size(path) -> int:
    """Bytes under path, links not followed. Run off the UI thread."""
    total = 0
    stack = [str(path)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _rmtree_checked(path, also_ok=None) -> bool:
    """Permanent delete after a last safety re-check. also_ok: extra
    predicate the real path must pass (ownership test of the caller)."""
    rp = _real(path)
    if not os.path.lexists(rp):
        return True
    why = _unsafe_delete_target(rp)
    if why or (also_ok is not None and not also_ok(rp)):
        _NAGOLog.session(f"[wipe] refused {rp}: {why or 'failed ownership check'}")
        return False
    try:
        if os.path.isdir(rp) and not os.path.islink(rp):
            shutil.rmtree(rp)
        else:
            os.unlink(rp)
        return True
    except Exception as e:
        _NAGOLog.session(f"[wipe] couldn't delete {rp}: {e}")
        return False


def _nago_owned_path(rp: str) -> bool:
    """Inside a folder NAGO creates things in (its data, cache, prefixes)."""
    roots = [_real(NAGO_HOME), _real(THUMB_CACHE.parent), _real(PREFIXES_PATH)]
    try:
        roots.append(_real(get_prefixes_root()))
    except Exception:
        pass
    return any(_is_within(rp, r) and rp != r for r in roots)


def _hero_cache_files(hero_path: str) -> list:
    """The Edit banner's cached scalings of one hero image (_HeroBanner:
    key = path, mtime, size, width rounded to 64)."""
    from .widgets import _HERO_CACHE_DIR, _HERO_MEM  # late import: widgets imports this module
    out = []
    try:
        st = os.stat(hero_path)
        from PyQt6.QtGui import QImageReader
        iw = QImageReader(hero_path).size().width()
        if iw <= 0:
            return out
        widths = set(range(64, iw + 64, 64)) | {iw}
        for tw in widths:
            key = (hero_path, st.st_mtime_ns, st.st_size, min(iw, tw))
            f = _HERO_CACHE_DIR / (hashlib.sha1(repr(key).encode()).hexdigest() + ".png")
            if f.exists():
                out.append(f)
        for k in [k for k in _HERO_MEM if k and k[0] == hero_path]:
            _HERO_MEM.pop(k, None)
    except Exception:
        pass
    return out


def _wipe_entry_data(game: dict) -> None:
    """Everything NAGO keeps about an entry in its own files: the database
    row and its categories, cover, banner art and their caches, the game's
    log file, its GOG title cache line. Fast — runs on the UI thread. The
    big on-disk things (prefix, caches, backups, game folder) are separate."""
    from .art_workers import _thumb_cache_path  # late import: art_workers imports this module
    gid = game.get("id")
    _ic = (game.get("icon_path") or "").strip()
    if _ic:
        try:
            _ip = Path(_ic)
            if _ip.exists() and ART_PATH in _ip.parents:
                _ip.unlink()
        except Exception as e:
            _NAGOLog.session(f"[wipe] icon for {gid}: {e}")
    for k in ("cover_path", "hero_path"):
        v = (game.get(k) or "").strip()
        if not v or v == "-":
            continue
        try:
            p = Path(v)
            if k == "hero_path":
                for f in _hero_cache_files(v):
                    f.unlink(missing_ok=True)
            else:
                dprs = {1.0}
                app = QApplication.instance()
                if app is not None:
                    dprs |= {round(s.devicePixelRatio(), 3) for s in app.screens()}
                for d in dprs:
                    for scrim in (True, False):
                        cp = _thumb_cache_path(v, theme.CARD_W, theme.COVER_H, theme.COVER_RADIUS, d, scrim)
                        if cp is not None:
                            cp.unlink(missing_ok=True)
            if p.exists() and ART_PATH in p.parents:
                p.unlink()
        except Exception as e:
            _NAGOLog.session(f"[wipe] {k} for {gid}: {e}")
    try:
        logs = NAGO_HOME / "logs"
        stem = f"{slugify(game.get('name') or '')}_{gid}.log"
        import glob as _glob
        for f in logs.glob(_glob.escape(stem) + "*"):
            f.unlink(missing_ok=True)
    except Exception:
        pass
    gog = (game.get("gog_id") or "").strip()
    if gog:
        try:
            c = _load_gog_title_cache()
            if gog in c:
                c.pop(gog, None)
                _save_gog_title_cache()
        except Exception:
            pass
    try:
        con = db_con()
        con.execute("DELETE FROM game_categories WHERE game_id=?", (gid,))
        con.execute("DELETE FROM games WHERE id=?", (gid,))
        con.commit()
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[wipe] DB delete for {gid}: {e}")


def _pending_wipes() -> list:
    return [str(p) for p in (load_config().get("pending_wipes") or []) if p]


def _set_pending_wipes(paths: list) -> None:
    merge_save_config({"pending_wipes": sorted(set(paths))})


def _wipe_paths(paths: list) -> list:
    """Permanently delete NAGO-created leftovers (prefix, shader cache, comet
    cache, backups). Each must still pass the safety check and sit somewhere
    NAGO creates things, or be a Wine prefix. Returns what's left."""
    left = []
    for p in paths:
        rp = _real(p)
        ok = _rmtree_checked(
            rp, lambda r: _nago_owned_path(r) or is_wine_prefix(r))
        if not ok:
            left.append(p)
    return left


def _finish_pending_wipes() -> None:
    """Startup: finish wipes NAGO was quit in the middle of."""
    pend = _pending_wipes()
    if not pend:
        return
    # One retry only: the list is cleared now, on the UI thread (config writes
    # stay single-threaded), and the deleting happens off it so a big prefix
    # can't hold up the window. Anything refused or failing is logged.
    _set_pending_wipes([])

    def _work():
        left = _wipe_paths(pend)
        if left:
            _NAGOLog.session(f"[wipe] couldn't finish after a restart, left in place: {left}")
    threading.Thread(target=_work, daemon=True).start()


def _history_shell(game: dict) -> dict:
    gt = (game.get("game_type") or "").strip()
    return {
        "name": (game.get("name") or "").strip(),
        "game_type": gt,
        "exe_path": (game.get("exe_path") or "").strip(),
        "install_dir": (game.get("install_dir") or "").strip(),
        "store_key": _archive_store_key(gt, game.get("exe_path") or "", game.get("gog_id") or ""),
        "umu_store": (game.get("umu_store") or "").strip(),
        "gog_id": (game.get("gog_id") or "").strip(),
        "store_url": (game.get("store_url") or "").strip(),
        "launch_args": game.get("launch_args") or "",
        "env_vars": game.get("env_vars") or "",
        "playtime_minutes": int(game.get("playtime_minutes") or 0),
        "last_session_minutes": int(game.get("last_session_minutes") or 0),
        "last_played": game.get("last_played") or "",
        "rating": float(game.get("rating") or 0),
        "categories": "",
        # Save backups: the folder key (so a re-add finds its old backups)
        # and the save setup, so the match needn't be found and OK'd again.
        "backup_key": str(game.get("backup_key") or game.get("id") or ""),
        "ludusavi_title": (game.get("ludusavi_title") or "").strip(),
        "ludusavi_confirmed": int(game.get("ludusavi_confirmed") or 0),
        "use_ludusavi": int(game.get("use_ludusavi", 1) if game.get("use_ludusavi") is not None else 1),
        "custom_save_paths": game.get("custom_save_paths") or "",
    }


def _game_category_pairs(con, gid) -> list:
    """[[id, name], …] for a game's categories — the id survives a rename,
    the name covers a category deleted and made again."""
    try:
        return [[cid, name] for cid, name in con.execute(
            "SELECT c.id, c.name FROM categories c JOIN game_categories gc "
            "ON gc.category_id = c.id WHERE gc.game_id=? ORDER BY c.name", (gid,))]
    except Exception:
        return []


def _history_cat_pairs(row: dict) -> list:
    try:
        return [p for p in json.loads(row.get("categories") or "[]")
                if isinstance(p, list) and len(p) == 2]
    except Exception:
        return []


def _resolve_history_cats(con, pairs: list) -> list:
    """Category ids that still exist for saved [id, name] pairs: by id first
    (renamed is still the same category), else by name, else dropped."""
    have = {cid: name for cid, name in con.execute("SELECT id, name FROM categories")}
    by_name = {name: cid for cid, name in have.items()}
    out = []
    for cid, name in pairs:
        hit = cid if cid in have else by_name.get(name)
        if hit is not None and hit not in out:
            out.append(hit)
    return out


def history_cats_to_game(con, row: dict, gid: int) -> list:
    """Add the game back to the History entry's categories that still exist
    (on top of any it has). Returns its category ids afterwards."""
    for cid in _resolve_history_cats(con, _history_cat_pairs(row)):
        con.execute(
            "INSERT OR IGNORE INTO game_categories (game_id, category_id, sort_pos) "
            "VALUES (?, ?, (SELECT COALESCE(MAX(sort_pos), 0) + 1 FROM game_categories "
            "WHERE category_id=?))", (gid, cid, cid))
    return [r[0] for r in con.execute(
        "SELECT category_id FROM game_categories WHERE game_id=?", (gid,))]


def _history_match_sql(shell: dict) -> "tuple[str, tuple] | None":
    """WHERE clause finding History rows for the same game: Steam by AppID,
    otherwise the store id when there is one, else the exe path."""
    gt, key, exe = shell["game_type"], shell["store_key"], shell["exe_path"]
    if gt == "steam":
        return ("game_type='steam' AND store_key=?", (key,)) if key else None
    if key:
        return ("store_key=? AND store_key!='' AND game_type!='steam'", (key,))
    if exe:
        return ("exe_path=? AND game_type!='steam'", (exe,))
    return None


def history_saves_to_game(con, h: dict, gid: int) -> None:
    """Give a game back from History its save backups: the old folder key
    when the game has no backups of its own yet, and the save setup (match,
    mode, custom paths) when it has none of its own."""
    key = str(h.get("backup_key") or "").strip()
    row = con.execute("SELECT backup_key, ludusavi_title, custom_save_paths "
                      "FROM games WHERE id=?", (gid,)).fetchone()
    if row is None:
        return
    cur_key, cur_title, cur_paths = row
    own = NAGO_SAVE_BACKUPS / "games" / str(cur_key or gid)
    if key and key != str(gid) and not cur_key and not own.exists():
        con.execute("UPDATE games SET backup_key=? WHERE id=?", (key, gid))
    if not (cur_title or "").strip() and not (cur_paths or "").strip() and (
            (h.get("ludusavi_title") or "").strip() or (h.get("custom_save_paths") or "").strip()):
        con.execute("UPDATE games SET ludusavi_title=?, ludusavi_confirmed=?, "
                    "use_ludusavi=?, custom_save_paths=? WHERE id=?",
                    ((h.get("ludusavi_title") or "").strip(),
                     int(h.get("ludusavi_confirmed") or 0),
                     int(h.get("use_ludusavi") if h.get("use_ludusavi") is not None else 1),
                     h.get("custom_save_paths") or "", gid))


def history_add(game: dict) -> int:
    """Write the shell for `game`. A History row for the same game merges
    into it (playtime adds up — the two can only coexist if the game came
    back without being restored)."""
    sh = _history_shell(game)
    con = db_con()
    try:
        cats = _game_category_pairs(con, game.get("id")) if game.get("id") else []
        m = _history_match_sql(sh)
        old = con.execute("SELECT id, playtime_minutes, last_played, icon_path, rating, "
                          "categories FROM history WHERE " + m[0], m[1]).fetchall() if m else []
        keep_icon = ""
        for oid, opt, olp, oic, orat, ocats in old:
            if not sh["rating"] and orat:
                sh["rating"] = float(orat)
            for pr in _history_cat_pairs({"categories": ocats}):
                if pr[0] not in [c[0] for c in cats]:
                    cats.append(pr)
            sh["playtime_minutes"] += int(opt or 0)
            if (olp or "") > (sh["last_played"] or ""):
                sh["last_played"] = olp
            if oic and Path(oic).is_file():
                if keep_icon:
                    Path(oic).unlink(missing_ok=True)
                else:
                    keep_icon = oic
            con.execute("DELETE FROM history WHERE id=?", (oid,))
        sh["categories"] = json.dumps(cats)
        cols = list(_HISTORY_COLS)
        con.execute(
            f"INSERT INTO history ({', '.join(cols)}, moved_at) VALUES "
            f"({', '.join('?' for _ in cols)}, datetime('now'))",
            tuple(sh[c] for c in cols))
        hid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        if keep_icon:
            con.execute("UPDATE history SET icon_path=? WHERE id=?", (keep_icon, hid))
        con.commit()
        return hid
    finally:
        con.close()


def _hist_date(v: str) -> str:
    """Stored UTC timestamp as a local date, e.g. '12 Mar 2026'."""
    if not v:
        return ""
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        lo = dt.astimezone()
        return f"{lo.day} {_MONTH_ABBR[lo.month - 1]} {lo.year}"
    except Exception:
        return ""


_ICONS_DIR = ART_PATH / "icons"     # Library and History icons alike


def history_icon_file(path: str) -> str:
    """A History icon path that still points at a file: the stored one, else
    the same file name in the icons folder (icons used to live in
    covers/history/ and may have been moved by hand). '' when neither."""
    p = (path or "").strip()
    if not p:
        return ""
    if Path(p).is_file():
        return p
    alt = _ICONS_DIR / Path(p).name
    return str(alt) if alt.is_file() else ""


def history_keep_icon(game: dict, hid: int) -> str:
    """Hand the game's icon to its new History entry. The file stays where it
    is (covers/icons/ — Library numbers are never reused, so its name stays
    unique); the caller keeps it out of the entry wipe. '' when there is none."""
    ic = (game.get("icon_path") or "").strip()
    if not ic or not Path(ic).is_file():
        return ""
    try:
        con = db_con()
        prev = con.execute("SELECT icon_path FROM history WHERE id=?", (hid,)).fetchone()
        old = history_icon_file(prev[0]) if prev else ""
        if old and Path(old) != Path(ic):
            Path(old).unlink(missing_ok=True)   # a merged entry's older icon
        con.execute("UPDATE history SET icon_path=? WHERE id=?", (ic, hid))
        con.commit()
        con.close()
        return ic
    except Exception as e:
        _NAGOLog.session(f"[history] keeping icon for {hid}: {e}")
        return ""


def history_icon_to_game(con, h: dict, gid: int, name: str) -> None:
    """Hand a History entry's icon back to a Library entry (same file, just
    pointed at), unless that entry already has one — then it's deleted."""
    hi = history_icon_file(h.get("icon_path") or "")
    if not hi:
        return
    try:
        cur = con.execute("SELECT icon_path FROM games WHERE id=?", (gid,)).fetchone()
        if cur and cur[0] and Path(cur[0]).is_file():
            if Path(cur[0]) != Path(hi):
                Path(hi).unlink(missing_ok=True)
            return
        con.execute("UPDATE games SET icon_path=? WHERE id=?", (hi, gid))
    except Exception as e:
        _NAGOLog.session(f"[history] icon back to game {gid}: {e}")


def history_rows() -> list:
    try:
        con = db_con()
        cur = con.execute("SELECT * FROM history")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rows:
            # An icon moved by hand from covers/history/ to covers/icons/:
            # follow it and remember the new place.
            ip = (r.get("icon_path") or "").strip()
            if ip and not Path(ip).is_file():
                found = history_icon_file(ip)
                if found:
                    r["icon_path"] = found
                    con.execute("UPDATE history SET icon_path=? WHERE id=?", (found, r["id"]))
        con.commit()
        con.close()
        return rows
    except Exception as e:
        _NAGOLog.session(f"[warn] history_rows: {e}")
        return []


def history_backup_dirs(row: dict) -> list:
    try:
        return [Path(p) for p in json.loads(row.get("backups") or "[]") if p]
    except Exception:
        return []


def history_find_library_match(row: dict) -> "dict | None":
    """A Library/Tools entry that is the same game as History row `row`."""
    gt = row.get("game_type") or ""
    key = row.get("store_key") or ""
    exe = row.get("exe_path") or ""
    for r in _db_rows():
        if r.get("is_tool"):
            continue
        if gt == "steam" or r.get("game_type") == "steam":
            if gt == r.get("game_type") == "steam" and key and \
                    (r.get("exe_path") or "").strip() == key:
                return r
            continue
        rkey = _archive_store_key(r.get("game_type") or "", r.get("exe_path") or "",
                                  r.get("gog_id") or "")
        if key and rkey == key:
            return r
        if exe and (r.get("exe_path") or "").strip() and _real(r["exe_path"]) == _real(exe):
            return r
    return None


def restore_from_history(con, new_id: int, game_type: str, store_key: str,
                         exe_path: str, game_name: str, d: dict) -> "dict | None":
    """Add Game found this game in History: bring back its playtime, and its
    launch args and env vars when the runner family is the same and the new
    entry left those fields empty. The History row goes away."""
    sh = {"game_type": (game_type or "").strip().lower(), "store_key": store_key or "",
          "exe_path": (exe_path or "").strip()}
    m = _history_match_sql(sh)
    row = None
    if m:
        row = con.execute("SELECT * FROM history WHERE " + m[0] +
                          " ORDER BY moved_at DESC, id DESC LIMIT 1", m[1]).fetchone()
        cols = [x[0] for x in con.execute("SELECT * FROM history LIMIT 0").description]
    if row is None and exe_path and sh["game_type"] != "steam":
        cur = con.execute("SELECT * FROM history WHERE game_type!='steam' AND name=?",
                          (game_name,))
        cols = [x[0] for x in cur.description]
        for r in cur.fetchall():
            if Path(dict(zip(cols, r)).get("exe_path") or "").name == Path(exe_path).name:
                row = r
                break
    if row is None:
        return None
    h = dict(zip(cols, row))
    same = bool(_runtime_family(sh["game_type"])) and \
        _runtime_family(sh["game_type"]) == _runtime_family(h.get("game_type") or "")
    sets = {"playtime_minutes": int(h.get("playtime_minutes") or 0),
            "last_session_minutes": int(h.get("last_session_minutes") or 0),
            "last_played": h.get("last_played") or ""}
    if same:
        if not (d.get("launch_args") or "").strip() and h.get("launch_args"):
            sets["launch_args"] = h["launch_args"]
        if not (d.get("env_vars") or "").strip() and h.get("env_vars"):
            sets["env_vars"] = h["env_vars"]
    if sh["game_type"] == "steam":
        # Steam's own count may already be imported; keep whichever is higher
        # (no API key means Steam's is 0).
        cur_pt = con.execute("SELECT playtime_minutes FROM games WHERE id=?",
                             (new_id,)).fetchone()
        if cur_pt and int(cur_pt[0] or 0) >= sets["playtime_minutes"]:
            sets.pop("playtime_minutes")
    con.execute("UPDATE games SET " + ", ".join(f"{k}=?" for k in sets) +
                " WHERE id=?", tuple(sets.values()) + (new_id,))
    history_icon_to_game(con, h, new_id, game_name)
    if float(h.get("rating") or 0):
        con.execute("UPDATE games SET rating=? WHERE id=? AND COALESCE(rating, 0)=0",
                    (float(h["rating"]), new_id))
    history_cats_to_game(con, h, new_id)
    history_saves_to_game(con, h, new_id)
    con.execute("DELETE FROM history WHERE id=?", (h["id"],))
    con.commit()
    return {"archived_type": h.get("game_type") or "", "category_names": "",
            "runtime_settings": same}


class RemoveEntryDialog(_NAGODialog):
    """Remove a game or tool: the entry itself always goes (playtime,
    settings, cover, logs); switches pick which on-disk leftovers go with it.
    Only things that exist and that NAGO may delete get a switch. The game
    folder is the one dangerous choice — off, red when on, and only offered
    when _install_delete_target vouches for the path."""

    _sized = pyqtSignal(str, object)

    def __init__(self, game: dict, is_tool: bool, parent=None):
        super().__init__(parent)
        import html
        self.game = dict(game)
        self._accepted = False
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(520 + self._SHADOW * 2)
        others = _db_rows(exclude_id=game.get("id"))
        self.t_prefix = _prefix_wipe_target(game)
        self.t_shader = _shader_cache_target(game)
        self.t_backups = _game_backup_dirs(game, others)
        self.t_comet = _comet_gameplay_dirs(game, others)
        self.t_install, self._install_why = _install_delete_target(game, others)
        self._install_trash = bool(self.t_install) and _can_trash(self.t_install)
        if is_tool and self._install_why:
            self._install_why = (self._install_why.replace("Game folder", "Folder")
                                 .replace("the game's exe", "its exe"))
        noun = UTIL_NOUN if is_tool else "Game"
        where = f"{UTIL_NOUN_PLURAL.lower()} list" if is_tool else "library"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)
        tr = QHBoxLayout()
        tr.setSpacing(10)
        tr.addWidget(ph_label("trash", 22, "#ef4444"))
        t = QLabel(f"Remove {noun}")
        t.setObjectName("dlgTitle")
        tr.addWidget(t)
        tr.addStretch()
        v.addLayout(tr)
        name = html.escape(game.get("name") or "")
        # Utilities don't track playtime.
        what = "settings, cover and logs" if is_tool else "playtime, settings, cover and logs"
        msg = QLabel(f"<b>{name}</b> leaves your {where}, along with its {what}.")
        msg.setWordWrap(True)
        msg.setObjectName("msgBoxMessage")
        msg.setStyleSheet("font-size: 14px;")   # msgBox default (13px) reads small here
        v.addWidget(msg)
        self._wrap_labels = [msg]

        self.sw = {}
        rows = []
        self._pfx_has_game = _install_inside(game, self.t_prefix)
        if self.t_prefix:
            rows.append(("prefix", "Wine prefix", not self._pfx_has_game, [self.t_prefix]))
        if self.t_shader:
            rows.append(("shader", "Shader cache", True, [self.t_shader]))
        if self.t_backups:
            # Off by default: removing an entry (often to re-add it) must not
            # cost its save backups unless asked.
            rows.append(("backups", "Save backups", False, self.t_backups))
        if self.t_comet:
            rows.append(("comet", "GOG achievements cache", True, self.t_comet))
        if (game.get("game_type") or "") != "steam":
            rows.append(("install", f"{noun} installation", False,
                         [self.t_install] if self.t_install else []))
        if rows:
            sep = _HairLine()
            sep.setFrameShape(QFrame.Shape.HLine)
            sep.setObjectName("dialogSepFlush")
            sep.setFixedHeight(1)
            v.addWidget(sep)
            sub = QLabel("ALSO DELETE")
            sub.setObjectName("sectionLabel")
            v.addWidget(sub)
        self._paths = {}
        for key, label, on, paths in rows:
            cb = NAGOCheckBox(label)
            self._paths[key] = paths
            if key == "install":
                cb._danger = True
                if not self.t_install:
                    cb.setSwitch(self._install_why, label=label)
                    cb.setEnabled(False)
                else:
                    cb.setSwitch(self._desc(key, None), label=label)
            else:
                cb.setSwitch(self._desc(key, None), label=label)
            cb.setChecked(on)
            self.sw[key] = cb
            v.addWidget(cb)
            if paths:
                tip = "\n".join(_home_short(p) for p in paths)
                cb.setToolTip(tip)

        br = QHBoxLayout()
        br.setSpacing(8)
        br.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("secondary")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Remove")
        ok.setObjectName("danger")
        ok.clicked.connect(self._on_ok)
        br.addWidget(cancel)
        br.addWidget(ok)
        v.addSpacing(4)
        v.addLayout(br)

        self._sized.connect(self._on_sized)
        jobs = [(k, p) for k, p in self._paths.items() if p and k in self.sw
                and self.sw[k].isEnabled()]
        if jobs:
            def _work(jobs=jobs, sig=self._sized):
                for k, ps in jobs:
                    n = sum(_dir_size(p) for p in ps)
                    try:
                        sig.emit(k, n)
                    except RuntimeError:
                        return
            threading.Thread(target=_work, daemon=True).start()

    def _desc(self, key, size) -> str:
        sz = _human_size(size) if size is not None else "…"
        if key == "install":
            how = "Moves to Trash" if self._install_trash else "Deletes permanently"
            return f"{how} · {sz} · {_home_short(self.t_install)}"
        paths = self._paths.get(key) or []
        where = _home_short(paths[0]) if len(paths) == 1 else f"{len(paths)} folders"
        if key == "prefix" and self._pfx_has_game:
            return f"The game is installed inside it · {sz} · {where}"
        return f"{sz} · {where}"

    def _on_sized(self, key, n):
        cb = self.sw.get(key)
        if cb is not None:
            try:
                cb.setDescription(self._desc(key, int(n)))
            except RuntimeError:
                pass

    def _on_ok(self):
        self._accepted = True
        self.accept()

    def choice(self) -> dict:
        """What to delete, as {key: [paths]} for the switches left on."""
        out = {}
        for k, cb in self.sw.items():
            if cb.isEnabled() and cb.isChecked() and self._paths.get(k):
                out[k] = list(self._paths[k])
        if "install" in out:
            out["install_trash"] = self._install_trash
        return out
