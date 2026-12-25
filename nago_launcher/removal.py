"""Removing entries: what to delete and how, pending wipes, and the play history archive."""

from contextlib import closing
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal, Qt
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from .config import load_config, merge_save_config
from .common import (
    _home_short, _human_size, _MONTH_ABBR, ART_PATH, NAGO_HOME, NAGO_SAVE_BACKUPS,
    PREFIXES_PATH, THUMB_CACHE, TOOLS_HOME, UMU_HOME, UTIL_NOUN, UTIL_NOUN_PLURAL,
    XDG_DATA,
)
from .logs import _NAGOLog
from .db import db_con
from . import playtime
from .gog import COMET_XDG_DATA
from .icons import ph_label
from .widgets_base import _HairLine, _NAGODialog, NAGOCheckBox, NAGOHoldButton
from .prefix import (
    _norm_prefix_path, _trash_or_delete_path, get_prefixes_root, resolve_prefix,
    slugify, _prefix_folder_id, PrefixIndex, PrefixLookupError,
)
from .prefix_paths import (
    PENDING, directory_identity as _identity, has_wine_layout, is_wine_prefix, remap_prefix_path, wine_data_root,
)
from .prefix_recovery import history_prefix
from .tools import _game_shader_cache_dir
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
    "launch_args", "env_vars", "fsr4_upgrade", "optiscaler_dll", "reshade",
    "use_wined3d", "use_wow64", "use_wayland", "no_esync", "no_fsync",
    "no_ntsync", "legacy_mediaconv", "video_decode_mode", "vn_jp_locale",
    "legacy_dx", "sdl_input",
)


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
# History keeps a "shell" of a game you're done with: its name, playtime, cover,
# saves and where it lived. Its other settings are not kept, on purpose (owner,
# 25 Dec 2026). Remove keeps play statistics independently and picks which on-disk
# leftovers go with it. The finders below only ever return paths NAGO itself
# created for that one entry, and every delete re-checks its target first.

_HISTORY_COLS = ("launcher_key", "auto_backup", "name", "game_type", "exe_path", "install_dir", "store_key",
                 "companion_name", "companion_path", "steam_opts", "steam_opti_id",
                 "umu_store", "gog_id", "store_url", "launch_args", "env_vars",
                 "playtime_minutes", "last_session_minutes", "last_played",
                 "rating", "categories", "backup_key", "ludusavi_title",
                 "ludusavi_confirmed", "use_ludusavi", "custom_save_paths", "prefix_path", "prefix_owned",
                 "cover_path", "cover_src", "hidden")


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
    for p in (NAGO_HOME, NAGO_HOME / "recovery", TOOLS_HOME, PREFIXES_PATH, THUMB_CACHE.parent,
              NAGO_SAVE_BACKUPS):
        out.add(_real(p))
    try:
        root = get_prefixes_root()
        out.add(_real(root))
        out.add(_real(root / PENDING))
    except Exception:
        pass
    for s in ("/", "/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/boot",
              "/var", "/opt", "/srv", "/tmp", "/root", "/proc", "/sys", "/dev",
              "/run", "/mnt", "/media", "/home", "/efi", "/snap", "/nix"):
        out.add(s)
    return out


def _managed_overlap(target):
    managed = _real(NAGO_HOME / "companions")
    return _is_within(target, managed) or _is_within(managed, target)


def _contains_shortcut(target, path):
    # Protect both a symlink shortcut and the startup file it points to.
    return _is_within(_real(path), target) or _is_within(_real(Path(path).parent), target)


def _companion_conflict(path, game=None):
    target = _real(path)
    if _managed_overlap(target):
        return True
    # The current row may already be gone during the background wipe.
    linked = (game or {}).get("companion_path")
    if linked and _contains_shortcut(target, linked):
        return True
    try:
        with closing(db_con()) as con:
            return any(_contains_shortcut(target, row[0]) for row in con.execute(
                "SELECT companion_path FROM games WHERE companion_path != '' "
                "UNION ALL SELECT companion_path FROM history WHERE companion_path != ''"))
    except sqlite3.Error:
        return True


def _unsafe_delete_target(rp: str, *, prefix_trash=False) -> str:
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
    if _managed_overlap(rp):
        return "protected companion application"
    if _is_within(rp, _real(NAGO_HOME / "recovery")):
        return "inside NAGO recovery storage"
    for prot in _protected_dirs():
        if rp == prot:
            return "protected folder"
        if _is_within(prot, rp):          # rp sits above something protected
            return "it contains a protected folder"
    for sysd in ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
                 "/boot", "/efi", "/proc", "/sys", "/dev", "/run", "/var",
                 "/srv", "/root", "/snap", "/nix", "/tmp"):
        if _is_within(rp, sysd):
            # Fedora Atomic maps /home to /var/home. Only the user's own
            # home subtree qualifies, and only for recoverable prefix trash.
            if sysd == "/var" and prefix_trash:
                home = _real(Path.home())
                if _is_within(home, "/var/home") and _is_within(rp, home):
                    continue
            return "inside a system folder"
    try:
        if os.lstat(rp).st_uid != os.getuid():
            return "owned by another user"
    except OSError:
        return "can't be checked"
    return ""


def _db_rows(exclude_id=None, *, include_history=True, prefix_only=False) -> list | None:
    """A failed ownership query must never look like an empty library."""
    try:
        with closing(db_con()) as con:
            if prefix_only:
                columns = "name, game_type, exe_path, install_dir, prefix_path, prefix_owned, companion_path"
                cur = con.execute(f"SELECT id, {columns}, NULL AS move_source FROM games WHERE id IS NOT ? "
                                  f"UNION ALL SELECT 'history-' || id, {columns}, NULL FROM history "
                                  "UNION ALL SELECT 'move-' || game_id, '', '', '', '', target, 0, '', source "
                                  "FROM prefix_moves", (exclude_id,))
                fields = [d[0] for d in cur.description]
                return [dict(zip(fields, r)) for r in cur]
            cur = con.execute("SELECT * FROM games")
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur if r[0] != exclude_id]
            if include_history:
                cur = con.execute("SELECT 'history-' || id AS id, name, game_type, exe_path, "
                                  "install_dir, prefix_path, backup_key, gog_id, prefix_owned FROM history")
                cols = [d[0] for d in cur.description]
                rows.extend(dict(zip(cols, r)) for r in cur if r[0] != exclude_id)
            return rows
    except Exception as e:
        _NAGOLog.session(f"[warn] _db_rows: {e}")
        return None


def _safe_prefix_folder(path, exclude_id=None, *, confirmed=None):
    """Only the exact entries the user saw may share the target at deletion."""
    sharers = {}
    return (not _prefix_refusal(path, exclude_id, sharers)
            and sharers == (confirmed or {}))


def _prefix_refusal(path, exclude_id=None, sharers: "dict | None" = None, *, rows=None, index=None) -> str:
    """Return a refusal reason, or collect sharers by stable row ID for confirmation."""
    p = Path(path)
    if not p.exists():
        return "The prefix folder doesn't exist."
    if not _identity(p):
        return "The prefix folder is a link to another folder."
    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError):
        return "The prefix location couldn't be verified."
    for location in dict.fromkeys((p, resolved)):
        if {"steamapps", "compatdata"} & set(location.parts):
            return "It's inside a Steam library; Steam manages it."
        why = _unsafe_delete_target(str(location), prefix_trash=True)
        if why:
            return f"NAGO doesn't delete this location ({why})."
    if not has_wine_layout(p, require_local=True):
        return "The folder doesn't look like a Wine prefix."
    if rows is None:
        rows = _db_rows(prefix_only=True)
    if rows is None:
        return "The library couldn't be read to check who else uses it."

    def who(row):
        name = row.get("name") or "Another entry"
        return f"{name} (in History)" if str(row["id"]).startswith("history-") else name
    rp = str(resolved)
    normalized = _norm_prefix_path(rp)
    index = index or PrefixIndex()
    for row in rows:
        # Even the entry being removed cannot authorize deleting its companion.
        if row.get("companion_path") and _contains_shortcut(rp, row["companion_path"]):
            return f"This prefix contains a companion app for {who(row)}."
        if row["id"] == exclude_id:
            continue
        if row.get("move_source"):
            for path in (row["move_source"], row["prefix_path"]):
                real = _real(path)
                if _is_within(real, rp) or _is_within(rp, real):
                    return "An unfinished installer move needs this folder."
            continue
        stored = (row.get("prefix_path") or "").strip()
        other = stored
        if not other and isinstance(row["id"], int) and row.get("game_type") in ("proton", "gog"):
            try:
                other = resolve_prefix(row, persist=False, index=index)
            except PrefixLookupError as exc:
                return f"Could not verify the prefix for {who(row)}. {exc}"
        other = _norm_prefix_path(other) if other else ""
        # Sharing a prefix is distinct from storing an independent prefix
        # inside it. A borrower warning cannot authorize deleting both.
        overlaps = other and (_is_within(other, rp) or _is_within(rp, other))
        if overlaps and other != normalized:
            return f"This folder overlaps a separate prefix used by {who(row)}."
        # '<slug>@<id>' only names a row's prefix when the row stores none:
        # a stored path replaces the derived one. The Two Prefixes "Use Old"
        # repoints the entry at the old prefix before trashing its @<id> one.
        if ((not stored and _prefix_folder_id(p.name) == str(row["id"])) or
                overlaps):
            if sharers is None:
                return f"{who(row)} uses this prefix too."
            sharers[row["id"]] = who(row)
            continue
        for key in ("exe_path", "install_dir"):
            value = row.get(key)
            if value and _is_within(_real(value), rp):
                if sharers is None:
                    return f"{who(row)} is installed inside this prefix."
                sharers[row["id"]] = who(row)
                break
    return ""


def _prefix_owner(rows, pfx, index) -> str | None:
    """Name of the entry that created `pfx` (prefix_owned=1, same folder),
    other than `game`; empty if absent, None if ownership is unknown."""
    want = _norm_prefix_path(str(pfx))
    for row in rows:
        if row.get("prefix_owned") not in (1, "1") or row.get("game_type") not in ("proton", "gog"):
            continue
        try:
            if _norm_prefix_path(str(resolve_prefix(row, persist=False, index=index))) == want:
                name = row.get("name") or "another entry"
                return f"{name} (in History)" if str(row["id"]).startswith("history-") else name
        except Exception:
            return None
    return ""


def prefix_delete_plan(game: dict) -> dict:
    """What deleting this entry's prefix involves, for the card's Delete
    Prefix: {pfx, why, sharers, owner}. pfx is set when it may go once the
    user accepts that `sharers` lose it too. The entry that created a prefix
    can delete it even when others borrow it; a borrower is pointed at that
    entry (`owner`), or may delete it itself once the owner is gone. Without
    that, owner and borrower each blocked the other and nobody could."""
    out = {"pfx": None, "why": "", "sharers": [], "owner": ""}
    if (game.get("game_type") or "") not in ("proton", "gog"):
        out["why"] = "Only Proton and GOG entries have a prefix NAGO manages."
        return out
    index = PrefixIndex()
    try:
        pfx = resolve_prefix(game, persist=False, index=index)
    except Exception as e:
        out["why"] = f"The prefix couldn't be found ({e})."
        return out
    rows = _db_rows(prefix_only=True)
    if rows is None:
        out["why"] = "The library couldn't be read to check who else uses it."
        return out
    if game.get("prefix_owned") not in (1, "1"):
        others = (row for row in rows if row["id"] != game.get("id"))
        out["owner"] = _prefix_owner(others, pfx, index)
        if out["owner"] is None:
            out["why"] = "The prefix owner couldn't be verified. Please try again."
            return out
        if out["owner"]:
            if out["owner"].endswith(" (in History)"):
                out["why"] = f"This prefix belongs to {out['owner']}. Restore that entry to manage it."
                return out
            out["why"] = (f"This prefix was created by {out['owner']}. "
                          f"Delete it from there (right-click {out['owner']} → Delete Prefix).")
            return out
    sharers = {}
    why = _prefix_refusal(pfx, game.get("id"), sharers, rows=rows, index=index)
    if why:
        out["why"] = why
        return out
    out["pfx"] = Path(pfx)
    out["confirmed"] = sharers
    out["sharers"] = list(sharers.values())
    return out


def _prefix_wipe_target(game: dict) -> "Path | None":
    return prefix_wipe_check(game)[0]


def prefix_wipe_check(game: dict) -> "tuple[Path | None, str]":
    """(the prefix, '') when NAGO may delete it, else (None, why not)."""
    if (game.get("game_type") or "") not in ("proton", "gog"):
        return None, "Only Proton and GOG entries have a prefix NAGO manages."
    if game.get("prefix_owned") not in (1, "1"):
        return None, ("This entry uses a prefix it didn't create (picked from "
                      "another entry's), so it isn't this entry's to delete.")
    try:
        pfx = resolve_prefix(game, persist=False)
    except Exception as e:
        return None, f"The prefix couldn't be found ({e})."
    why = _prefix_refusal(pfx, game.get("id"))
    return (None, why) if why else (Path(pfx), "")


def _short_prefix_why(why: str) -> str:
    """prefix_wipe_check's sentence, cut to fit one switch description line
    (the full sentence stays in the row's tooltip)."""
    if not why:
        return ""
    if why.startswith("This entry uses a prefix it didn't create"):
        return "Refused: borrowed from another entry"
    if why.startswith("The prefix couldn't be found"):
        return "Refused: the prefix couldn't be found"
    location = re.fullmatch(r"NAGO doesn't delete this location \((.+)\)\.", why)
    if location:
        return f"Refused: {location[1]}"
    return "Refused: " + why.rstrip(".")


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
    """Only keyed backups have provable ownership. Preserve legacy title folders."""
    key = str(game.get("backup_key") or game.get("id") or "")
    if not key.isdecimal():
        return []
    if others is None:
        others = _db_rows(exclude_id=game.get("id"))
    if others is None or any(str(r.get("backup_key") or r["id"]) == key for r in others):
        return []
    own = NAGO_SAVE_BACKUPS / "games" / key
    return [own] if _identity(own) else []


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
    if others is None:
        return []
    if gog_id and any((r.get("gog_id") or "").strip() == gog_id for r in others):
        return []
    out = []
    try:
        for info in Path(root).glob("goggame-*.info"):
            try:
                cid = str(json.loads(info.read_text(encoding="utf-8-sig", errors="replace")).get("clientId") or "").strip()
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
    eligible — uninstalling them is Steam's job.

    A folder INSIDE another entry's folder (a mod manager in its own
    subfolder of the game) is allowed, but only when it can go to the Trash:
    the checks above prove it holds none of that entry's exe or prefix, yet
    can't prove the parent game needs nothing in it, so it must be
    recoverable. The dialog names the parent (_inside_entry_folder)."""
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
    if _companion_conflict(rp, game):
        return None, "Refused: a companion app may use this folder"
    why = _unsafe_delete_target(rp)
    if why:
        return None, f"Refused: {why}"
    exe = (game.get("exe_path") or "").strip()
    if not exe or not _is_within(_real(exe), rp) or _real(exe) == rp:
        return None, "Refused: the game's exe isn't inside it"
    if has_wine_layout(rp):
        return None, "Use the Wine prefix option for this folder"
    if game.get("prefix_path") and _is_within(_real(game["prefix_path"]), rp):
        return None, "This folder contains the Wine prefix"
    if "steamapps" in Path(rp).parts:
        return None, "Refused: inside a Steam library"
    try:
        if (Path(rp) / "steamapps").exists():
            return None, "Refused: holds a Steam library"
    except OSError:
        return None, "Refused: can't be checked"
    if others is None:
        others = _db_rows(exclude_id=game.get("id"))
    if others is None:
        return None, "Could not verify ownership"
    for r in others:
        for k in ("exe_path", "install_dir", "prefix_path"):
            v = (r.get(k) or "").strip()
            if not v or (k == "exe_path" and r.get("game_type") == "steam"):
                continue
            rv = _real(v)
            if _is_within(rv, rp):
                return None, f"Refused: holds files of {r.get('name') or 'another entry'}"
            # rp == rv was refused just above ("holds files of"), so this is
            # a strict subfolder of the other entry's folder.
            if k == "install_dir" and _is_within(rp, rv) and not _can_trash(rp):
                return None, (f"Refused: inside {r.get('name') or 'another entry'}'s "
                              "folder and can't go to Trash")
    # Stored prefix paths (custom locations) are checked above. An entry with
    # none uses <prefixes folder>/<slug>@<id>, covered by this check:
    if _is_within(rp, _real(NAGO_SAVE_BACKUPS)):
        return None, "This is a save backup folder"
    for prot in (NAGO_HOME, get_prefixes_root()):
        if _is_within(_real(prot), rp):
            return None, "Refused: holds NAGO's own files"
    return Path(rp), ""


def _inside_entry_folder(path, others) -> str:
    """Name of another entry whose folder holds `path` as a subfolder, or ''."""
    rp = _real(path)
    for r in others or ():
        v = (r.get("install_dir") or "").strip()
        if v and _is_within(rp, _real(v)) and rp != _real(v):
            return r.get("name") or "another entry"
    return ""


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
    if _companion_conflict(path):
        return False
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
    # The target itself must not be a link (links above it are fine, see
    # _identity); the deletion runs on the resolved path.
    if os.path.islink(str(path).rstrip("/")):
        return False
    if not os.path.lexists(rp):
        return True
    why = _unsafe_delete_target(rp)
    if why or _companion_conflict(rp) or (also_ok is not None and not also_ok(rp)):
        _NAGOLog.session(f"[wipe] refused {rp}: {why or 'failed ownership check'}")
        return False
    def _unlock(func, p, exc):
        # A write-protected folder (store launchers leave some) blocks the
        # delete of everything in it. Ours to delete was checked above, so
        # give the owner write access and retry once; else re-raise.
        if not isinstance(exc, PermissionError):
            raise exc
        parent = os.path.dirname(p)
        os.chmod(parent, os.stat(parent).st_mode | 0o700)
        if os.path.isdir(p) and not os.path.islink(p):
            os.chmod(p, os.stat(p).st_mode | 0o700)
        func(p)

    try:
        if os.path.isdir(rp) and not os.path.islink(rp):
            if sys.version_info >= (3, 12):
                shutil.rmtree(rp, onexc=_unlock)
            else:
                shutil.rmtree(rp, onerror=lambda func, p, info: _unlock(func, p, info[1]))
        else:
            os.unlink(rp)
        return True
    except Exception as e:
        _NAGOLog.session(f"[wipe] couldn't delete {rp}: {e}")
        return False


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
    """Post-commit cleanup of cover, banner art and their caches, the game's
    log file, its GOG title cache line. Fast — runs on the UI thread. The
    big on-disk things (prefix, caches, backups, game folder) are separate."""
    gid = game.get("id")
    for k in ("icon_path", "cover_path", "hero_path"):
        v = (game.get(k) or "").strip()
        if v and v != "-":
            _delete_picture(v)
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


def _delete_row(con, game):
    fields = ("id", "game_type", "exe_path", "prefix_path", "prefix_owned", "install_dir", "backup_key")
    where = " AND ".join(f"{key} IS ?" for key in fields)
    values = tuple(game[key] for key in fields)
    if con.execute(f"DELETE FROM games WHERE {where}", values).rowcount != 1:
        raise RuntimeError("The library entry has changed.")


def remove_row(game):
    from .recovery import snapshot
    snapshot("remove-utility" if game.get("is_tool") else "remove-game",
             name=game.get("name"), entry_id=game["id"])
    with closing(db_con()) as con, con:
        _delete_row(con, game)


def _finish_pending_wipes():
    # Path-only jobs from prior builds have no durable proof of identity.
    cfg = load_config()
    pending = cfg.get("pending_wipes")
    if pending:
        merge_save_config({"pending_wipes": [],
                           "quarantined_wipes": (cfg.get("quarantined_wipes") or []) + pending})
        _NAGOLog.session("[wipe] Interrupted deletions preserved for manual review.")


def _wipe_paths(paths, game=None, identities=None, *, permanent=False, no_trash=None):
    """Revalidate each approved resource. Never replay bare paths.

    Trash first: the dialog promises everything goes to the Trash. A folder
    that passed every safety check but that the Trash refused goes into
    `no_trash` (when given), so the caller can ask the user about deleting
    it for good; quietly keeping it is how orphaned prefixes piled up.
    permanent=True is that second step, after the user said yes: the same
    checks again, then a real delete."""
    from .backup_engine import _lock_for
    from .prefix import prefix_in_use_reason

    def remove_one(p, expected):
        if not expected or _identity(p) != expected or _companion_conflict(p, game):
            return False
        rows = _db_rows()
        if rows is None or any(r["id"] == game.get("id") for r in rows):
            return False
        allowed = _game_backup_dirs(game, rows)
        if game.get("id"):
            if p == _prefix_wipe_target(game):
                def safe(rp=None):
                    return (_identity(p) == expected and _safe_prefix_folder(p)
                            and not prefix_in_use_reason(p))
                if permanent:
                    return safe() and _rmtree_checked(p, lambda rp: safe())
                if _trash_or_delete_path(p) != "failed":
                    return True
                if no_trash is not None and safe():
                    no_trash.append(p)
                return False
            allowed.extend(_comet_gameplay_dirs(game, rows))
            allowed.append(_shader_cache_target(game))
        if p not in allowed or _identity(p) != expected:
            return False
        if permanent:
            return _rmtree_checked(p, lambda rp: _identity(p) == expected)
        if _move_to_trash(p):
            return True
        if no_trash is not None and _identity(p) == expected:
            no_trash.append(p)
        return False

    if not game or not identities:
        return list(paths)
    left = []
    with _lock_for(game):
        for path in paths:
            try:
                if not remove_one(Path(path), identities.get(str(path))):
                    left.append(path)
            except Exception as exc:
                _NAGOLog.session(f"[wipe] kept {path}: {exc}")
                left.append(path)
    return left


def _history_shell(game: dict) -> dict:
    gt = (game.get("game_type") or "").strip()
    return {
        "name": (game.get("name") or "").strip(),
        "game_type": gt,
        "steam_opts": (game.get("steam_opts") or "") if gt == "steam" else "",
        "steam_opti_id": (game.get("steam_opti_id") or game.get("id") or 0) if gt == "steam" else 0,
        "exe_path": (game.get("exe_path") or "").strip(),
        "install_dir": (game.get("install_dir") or "").strip(),
        "launcher_key": game.get("launcher_key") or "",
        "auto_backup": int(bool(game.get("auto_backup"))),
        "store_key": _archive_store_key(gt, game.get("exe_path") or "", game.get("gog_id") or ""),
        "umu_store": (game.get("umu_store") or "").strip(),
        "gog_id": (game.get("gog_id") or "").strip(),
        "companion_name": game.get("companion_name") or "",
        "companion_path": game.get("companion_path") or "",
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
        "prefix_path": str(resolve_prefix(game, persist=False)) if gt in ("proton", "gog") else "",
        "prefix_owned": int(game.get("prefix_owned", 1) or 0),
        "cover_path": game.get("cover_path") or "",
        "cover_src": game.get("cover_src") or "",
        "hidden": int(bool(game.get("hidden"))),
    }


HISTORY_BACKUPS: set = set()        # History IDs whose saves are being backed up


def history_entry(row: dict) -> dict:
    """A History row with the ID the ownership checks know it by."""
    return dict(row, id=f"history-{row['id']}")


def _history_prefix_left(row: dict) -> bool:
    """This History entry's prefix is on disk and no other entry uses it."""
    path = (row.get("prefix_path") or "").strip()
    if (row.get("game_type") not in ("proton", "gog") or not row.get("prefix_owned")
            or not path or not Path(path).is_dir()):
        return False
    rows = _db_rows(prefix_only=True)
    if rows is None:
        return True                     # can't tell, so don't let go of it
    want, me, index = _norm_prefix_path(path), history_entry(row)["id"], PrefixIndex()
    for other in rows:
        if other["id"] == me or other["move_source"]:
            continue
        used = (other["prefix_path"] or "").strip()
        if not used and isinstance(other["id"], int) and other["game_type"] in ("proton", "gog"):
            try:
                used = str(resolve_prefix(other, persist=False, index=index))
            except PrefixLookupError:
                continue
        if used and _norm_prefix_path(used) == want:
            return False
    return True


def history_leftovers(row: dict) -> bool:
    """Something on disk belongs to this History entry alone. Dropping the
    entry would leave that behind with nothing in NAGO pointing to it."""
    return _history_prefix_left(row) or bool(_game_backup_dirs(history_entry(row)))


def forget_unused_opti(opti_id) -> None:
    """Drop a Steam game's OptiScaler settings once no entry uses them."""
    opti_id = int(opti_id or 0)
    if not opti_id:
        return
    with closing(db_con()) as con:
        if con.execute("SELECT 1 FROM games WHERE id=? OR steam_opti_id=? UNION ALL "
                       "SELECT 1 FROM history WHERE steam_opti_id=?", (opti_id,) * 3).fetchone():
            return
    from .optiscaler import optiscaler_forget_game
    optiscaler_forget_game(opti_id)


def drop_unused_art(*paths) -> None:
    """Delete pictures that no entry shows any more. Call after the commit."""
    try:
        with closing(db_con()) as con:
            used = {p for row in con.execute(
                "SELECT cover_path, hero_path, icon_path FROM games "
                "UNION ALL SELECT cover_path, '', icon_path FROM history") for p in row}
    except sqlite3.Error as e:
        _NAGOLog.session(f"[warn] unused art kept: {e}")
        return
    for path in {p for p in paths if p} - used:
        _delete_picture(path)


def _delete_picture(path: str) -> None:
    """One cover or icon of NAGO's, with every scaled copy of it."""
    from .art_workers import _thumb_cache_path  # late import: art_workers imports this module
    try:
        p = Path(path)
        for f in _hero_cache_files(path):       # a game with no hero shows its cover there
            f.unlink(missing_ok=True)
        dprs = {1.0}
        app = QApplication.instance()
        if app is not None:
            dprs |= {round(s.devicePixelRatio(), 3) for s in app.screens()}
        rect = theme.cover_rect(theme.CARD_W, theme.COVER_H)
        for d in dprs:
            for scrim in (True, False):
                cp = _thumb_cache_path(path, rect.width(), rect.height(), theme.COVER_RADIUS, d, scrim)
                if cp is not None:
                    cp.unlink(missing_ok=True)
        if p.exists() and ART_PATH.resolve() in p.resolve().parents:
            p.unlink()
    except Exception as e:
        _NAGOLog.session(f"[wipe] picture {path}: {e}")


def sweep_shader_caches() -> None:
    """Delete shader caches of games that are gone. Older versions left one
    behind on every move to History. IDs are never used twice, and a shader
    cache only holds what the game can build again. Runs off the UI thread."""
    root = _game_shader_cache_dir(0).parent
    try:
        found = [d for d in root.iterdir()
                 if d.name.isdecimal() and d.is_dir() and not d.is_symlink()]
        if not found:
            return
        # Read the library second: a game added meanwhile is then in it.
        with closing(db_con()) as con:
            known = {str(gid) for gid, in con.execute("SELECT id FROM games")}
    except (OSError, sqlite3.Error):
        return
    for d in found:
        if d.name not in known and _rmtree_checked(d):
            _NAGOLog.session(f"[startup] removed the shader cache of a game that's gone: {d}")


def _game_category_pairs(con, gid) -> list:
    """[[id, name], …] for a game's categories — the id survives a rename,
    the name covers a category deleted and made again."""
    return [[cid, name] for cid, name in con.execute(
            "SELECT c.id, c.name FROM categories c JOIN game_categories gc "
            "ON gc.category_id = c.id WHERE gc.game_id=? ORDER BY c.name", (gid,))]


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


def _history_candidates(con, game):
    cur = con.execute("SELECT * FROM history")
    cols = [d[0] for d in cur.description]
    return playtime.candidates(game, (dict(zip(cols, r)) for r in cur))


def remap_saved_paths(con, gid, old):
    """Only rewrite explicit descendants of the archived prefix."""
    if not old or not Path(old).is_absolute() or Path(old) == Path("/"):
        return
    row = con.execute("SELECT game_type, prefix_path, custom_save_paths FROM games WHERE id=?",
                      (gid,)).fetchone()
    if not row or row[0] not in ("proton", "gog") or not row[1] or not row[2]:
        return
    try:
        paths = json.loads(row[2])
    except ValueError:
        return
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return
    # The old install may be gone. Read its layout from the saved path,
    # then resolve the new Windows tree from the destination on disk.
    target = Path(row[1])
    windows = wine_data_root(target)
    adjusted = []
    for value in paths:
        mapped = remap_prefix_path(value, old, target)
        if mapped:
            parts = Path(mapped).relative_to(target).parts
            if parts[:2] == ("pfx", "drive_c"):
                mapped = str(windows.joinpath(*parts[1:]))
            elif parts[:1] == ("drive_c",):
                mapped = str(windows.joinpath(*parts))
        adjusted.append(mapped or value)
    if adjusted != paths:
        con.execute("UPDATE games SET custom_save_paths=? WHERE id=?",
                    (json.dumps(adjusted), gid))


def history_saves_to_game(con, h: dict, gid: int) -> str | None:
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
    if key.isdecimal() and key != str(gid) and not cur_key and not own.exists():
        con.execute("UPDATE games SET backup_key=? WHERE id=?", (key, gid))
    if not (cur_title or "").strip() and not (cur_paths or "").strip() and (
            (h.get("ludusavi_title") or "").strip() or (h.get("custom_save_paths") or "").strip()):
        con.execute("UPDATE games SET ludusavi_title=?, ludusavi_confirmed=?, "
                    "use_ludusavi=?, custom_save_paths=? WHERE id=?",
                    ((h.get("ludusavi_title") or "").strip(),
                     int(h.get("ludusavi_confirmed") or 0),
                     int(h.get("use_ludusavi") if h.get("use_ludusavi") is not None else 1),
                     h.get("custom_save_paths") or "", gid))
        remap_saved_paths(con, gid, h.get("prefix_path"))
        if h.get("auto_backup"):
            if h.get("use_ludusavi") != 0:
                valid = bool(h.get("ludusavi_confirmed") and (h.get("ludusavi_title") or "").strip())
            else:
                try:
                    paths = json.loads(h.get("custom_save_paths") or "[]")
                    valid = isinstance(paths, list) and paths and all(
                        isinstance(p, str) and Path(p).is_absolute() and Path(p).name
                        and ".." not in Path(p).parts for p in paths)
                except ValueError:
                    valid = False
            if valid:
                con.execute("UPDATE games SET auto_backup=1 WHERE id=?", (gid,))
        return con.execute("SELECT prefix_path FROM games WHERE id=?", (gid,)).fetchone()[0] or h.get("prefix_path")
    return None


def history_add(game: dict, *, remove=False) -> int:
    """Merge only an unambiguous entry. Overlapping totals must not be added twice."""
    if remove:
        from .recovery import snapshot
        snapshot("move-to-history", name=game.get("name"), entry_id=game["id"])
    sh = _history_shell(game)
    gone_opti = 0
    con = db_con()
    try:
        con.execute("BEGIN IMMEDIATE")
        # A session or Steam sync may have finished since the card was loaded.
        if remove:
            latest = con.execute("SELECT playtime_minutes,last_session_minutes,last_played "
                                 "FROM games WHERE id=?", (game["id"],)).fetchone()
            if latest:
                sh.update(playtime_minutes=int(latest[0] or 0), last_session_minutes=int(latest[1] or 0),
                          last_played=latest[2] or "")
        cats = _game_category_pairs(con, game.get("id")) if game.get("id") else []
        score, matches = _history_candidates(con, sh)
        old = matches if score >= 2 and len(matches) == 1 else []
        keep_icon, spare = "", []
        for prior in old:
            oid, opt, olp, oic, orat, ocats = (prior[k] for k in (
                "id", "playtime_minutes", "last_played", "icon_path", "rating", "categories"))
            if not sh["companion_path"] and prior.get("companion_path"):
                sh.update(companion_path=prior["companion_path"], companion_name=prior["companion_name"])
            if not sh["rating"] and orat:
                sh["rating"] = float(orat)
            for pr in _history_cat_pairs({"categories": ocats}):
                if pr[0] not in [c[0] for c in cats]:
                    cats.append(pr)
            sh["playtime_minutes"] = max(sh["playtime_minutes"], int(opt or 0))
            if (olp or "") > (sh["last_played"] or ""):
                sh["last_played"] = olp
                sh["last_session_minutes"] = int(prior.get("last_session_minutes") or 0)
            # The older entry goes, unless a prefix or backups on disk would
            # then belong to nobody. Its backups move over if this game has none.
            backups = _game_backup_dirs(history_entry(prior))
            if _history_prefix_left(prior) or (
                    backups and (NAGO_SAVE_BACKUPS / "games" / sh["backup_key"]).exists()):
                continue
            if backups:
                sh["backup_key"] = prior["backup_key"]
            # Save folders inside the older entry's own prefix went with it.
            usable = not prior["custom_save_paths"] or prior["prefix_path"] == sh["prefix_path"]
            if usable and not sh["ludusavi_title"] and not sh["custom_save_paths"]:
                sh.update({k: prior[k] for k in ("ludusavi_title", "ludusavi_confirmed",
                                                 "use_ludusavi", "custom_save_paths", "auto_backup")})
            if oic and Path(oic).is_file() and not keep_icon:
                keep_icon = oic
            if prior["cover_path"] and not sh["cover_path"]:
                sh.update(cover_path=prior["cover_path"], cover_src=prior["cover_src"])
            spare += [oic, prior["cover_path"]]
            gone_opti = prior["steam_opti_id"]
            con.execute("DELETE FROM history WHERE id=?", (oid,))
        sh["categories"] = json.dumps(cats)
        cols = list(_HISTORY_COLS)
        con.execute(
            f"INSERT INTO history ({', '.join(cols)}, moved_at) VALUES "
            f"({', '.join('?' for _ in cols)}, datetime('now'))",
            tuple(sh[c] for c in cols))
        hid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        if remove:
            _delete_row(con, game)
            keep_icon = game.get("icon_path") or keep_icon
        if keep_icon:
            con.execute("UPDATE history SET icon_path=? WHERE id=?", (keep_icon, hid))
        con.commit()
    finally:
        con.close()
    drop_unused_art(*spare)
    forget_unused_opti(gone_opti)
    return hid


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


def history_art_to_game(con, h: dict, gid: int) -> list:
    """Hand a History entry's icon and cover to a Library entry that has none
    (same files, just pointed at). Returns the ones it didn't need, for
    drop_unused_art after the commit."""
    spare = []
    icon, cover = con.execute("SELECT icon_path, cover_path FROM games WHERE id=?", (gid,)).fetchone()
    for kind, have, path in (("icon", icon, history_icon_file(h.get("icon_path") or "")),
                             ("cover", cover, h.get("cover_path") or "")):
        if not path or not Path(path).is_file():
            continue
        if have and Path(have).is_file():
            spare.append(path)
        else:
            con.execute(f"UPDATE games SET {kind}_path=?, {kind}_src=? WHERE id=?",
                        (path, h.get(f"{kind}_src") or "", gid))
    return spare


def history_rows() -> "list | None":
    """None when the database couldn't be read."""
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
        return None


def history_find_library_match(row: dict) -> "dict | None":
    """A Library/Tools entry that is the same game as History row `row`."""
    games = (g for g in _db_rows(include_history=False) or [] if not g.get("is_tool"))
    score, matches = playtime.candidates(row, games)
    return matches[0] if score >= 2 and len(matches) == 1 else None


def restore_from_history(con, new_id: int, game_type: str, store_key: str,
                         exe_path: str, game_name: str, d: dict, confirm=None) -> "dict | None":
    """Add Game found this game in History: bring back its playtime, and its
    launch args and env vars when the runner family is the same and the new
    entry left those fields empty. The History row goes away."""
    sh = dict(d, name=game_name, game_type=game_type, store_key=store_key, exe_path=exe_path)
    score, matches = _history_candidates(con, sh)
    # A different store or runtime can reuse playtime independently. Leave
    # its History settings and backup ownership with the original entry.
    if score == 1:
        key = playtime.product(sh)
        matches = [prior for prior in matches
                   if _runtime_family(game_type) == _runtime_family(prior["game_type"])
                   and not (key and playtime.product(prior))]
    if not matches:
        return None
    h = matches[0] if score >= 2 and len(matches) == 1 else None
    if not h and confirm:
        for prior in matches:
            if confirm(prior, True):
                h = prior
                break
    if not h:
        return None
    direct = score >= 2 and (score == 3 or h.get("exe_path") == exe_path)
    same = bool(_runtime_family(sh["game_type"])) and \
        _runtime_family(sh["game_type"]) == _runtime_family(h.get("game_type") or "")
    playtime.restore_minutes(con, new_id, h)
    sets = {}
    if game_type == h.get("game_type") == "steam" and exe_path == h.get("exe_path") and h.get("steam_opti_id"):
        sets.update(steam_opts=h["steam_opts"], steam_opti_id=h["steam_opti_id"])
    if h.get("companion_path") and not d.get("companion_path"):
        sets.update(companion_path=h["companion_path"], companion_name=h["companion_name"])
    if same:
        for field in ("launch_args", "env_vars"):
            if not (d.get(field) or "").strip() and h.get(field):
                sets[field] = h[field]
    if sets:
        con.execute("UPDATE games SET " + ", ".join(f"{k}=?" for k in sets) +
                    " WHERE id=?", tuple(sets.values()) + (new_id,))
    spare = history_art_to_game(con, h, new_id)
    if float(h.get("rating") or 0):
        con.execute("UPDATE games SET rating=? WHERE id=? AND COALESCE(rating, 0)=0",
                    (float(h["rating"]), new_id))
    history_cats_to_game(con, h, new_id)
    # Pin before remapping custom saves. An explicit selection or an installer
    # always wins over a prior History location.
    restored_pin = ""
    if (direct and same and game_type in ("proton", "gog") and h.get("prefix_path")
            and not d.get("_prefix_dropdown_choice") and not d.get("tmp_prefix_path")):
        restored_pin, owned = history_prefix(con, h, new_id)
        con.execute("UPDATE games SET prefix_path=?, prefix_owned=? WHERE id=?",
                    (restored_pin, owned, new_id))
    source_prefix = history_saves_to_game(con, h, new_id)
    con.execute("DELETE FROM history WHERE id=?", (h["id"],))
    con.commit()
    drop_unused_art(*spare)
    return {"archived_type": h.get("game_type") or "", "category_names": "",
            "runtime_settings": same, "save_prefix": source_prefix, "restored_pin": restored_pin,
            "previous_prefix": h.get("prefix_path") if same and direct and h.get("prefix_owned") else ""}


class _SizeRelay(QObject):
    sized = pyqtSignal(str, object)


class RemoveEntryDialog(_NAGODialog):
    """Remove a game or tool: the entry always goes; switches pick which
    on-disk leftovers go with it, all of them to the Trash (only an
    installation on a drive without one is deleted for good, and its row
    says so).
    Only things that exist and that NAGO may delete get a working switch;
    the Wine prefix and the installation always show, greyed out with the
    reason when refused. The game folder is the one dangerous choice — off,
    red when on, and only enabled when _install_delete_target vouches for
    the path."""

    def __init__(self, game: dict, is_tool: bool, parent=None):
        super().__init__(parent)
        import html
        self.game = dict(game)
        self._is_tool = is_tool
        self._accepted = False
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(520 + self._SHADOW * 2)
        others = _db_rows(exclude_id=game.get("id"))
        if others is None:
            raise RuntimeError("Could not verify file ownership.")
        self.t_prefix, self._prefix_why = prefix_wipe_check(game)
        self.t_shader = _shader_cache_target(game)
        self.t_backups = _game_backup_dirs(game, others)
        self.t_comet = _comet_gameplay_dirs(game, others)
        self.t_install, self._install_why = _install_delete_target(game, others)
        self._install_trash = bool(self.t_install) and _can_trash(self.t_install)
        self._install_parent = (_inside_entry_folder(self.t_install, others)
                                if self.t_install else "")
        if is_tool and self._install_why:
            self._install_why = (self._install_why.replace("Game folder", "Folder")
                                 .replace("the game's exe", "its exe"))
        noun = UTIL_NOUN if is_tool else "Game"
        where = f"your {UTIL_NOUN_PLURAL.lower()} list" if is_tool else "your library"
        if str(game.get("id")).startswith("history-"):
            where = "History"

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
        note = "" if game.get("is_tool") else " Your playtime will be kept."
        msg = QLabel(f"Remove <b>{name}</b> from {where}?{note}")
        msg.setWordWrap(True)
        msg.setObjectName("msgBoxMessage")
        v.addWidget(msg)
        self._wrap_labels = [msg]

        self.sw = {}
        rows = []
        self._pfx_has_game = _install_inside(game, self.t_prefix)
        # Proton/GOG always get the row: refused, it shows why (greyed out,
        # like the installation row) instead of silently missing.
        if (game.get("game_type") or "") in ("proton", "gog"):
            rows.append(("prefix", "Wine prefix", False,
                         [self.t_prefix] if self.t_prefix else []))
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
        self.identities = {str(p): _identity(p) for _, _, _, paths in rows for p in paths}
        self._paths = {}
        for key, label, on, paths in rows:
            cb = NAGOCheckBox(label)
            cb._label_px, cb._desc_px = 15, 14      # tooltip size: no fine print
            cb._desc_elide = Qt.TextElideMode.ElideMiddle   # keep the path's end
            self._paths[key] = paths
            if key == "install":
                cb._danger = True
            refused = {"install": self._install_why,
                       "prefix": _short_prefix_why(self._prefix_why)}.get(key)
            if key in ("install", "prefix") and not paths:
                cb.setSwitch(refused, label=label)
                cb.setEnabled(False)
                cb.setToolTip(self._prefix_why if key == "prefix" else refused)
            else:
                cb.setSwitch(self._desc(key, None), label=label)
            cb.setChecked(on)
            self.sw[key] = cb
            v.addWidget(cb)
            if paths:
                tip = "\n".join(_home_short(p) for p in paths)
                cb.setToolTip(tip)
        # The installation inside the prefix goes with it: lock its switch on.
        if self._pfx_has_game and "install" in self.sw and "prefix" in self.sw:
            self.sw["prefix"].toggled.connect(self._sync_install)
            self._sync_install()
        if rows:
            # One line for all switches instead of "Moves to Trash" on each.
            perm = self.t_install is not None and not self._install_trash
            note = QLabel("Everything you switch on goes to the Trash"
                          + (", except where it says otherwise." if perm else "."))
            note.setWordWrap(True)
            note.setObjectName("msgBoxMessage")
            v.addWidget(note)
            self._wrap_labels.append(note)

        br = QHBoxLayout()
        br.setSpacing(8)
        br.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("secondary")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        # Hold to confirm only when something that matters is switched on
        # (installation, prefix, save backups); removing just the entry or
        # its caches stays a plain click.
        ok = NAGOHoldButton("Remove")
        ok.setObjectName("danger")
        ok.clicked.connect(self._on_ok)
        self._ok = ok
        for _k in ("install", "prefix", "backups"):
            if _k in self.sw:
                self.sw[_k].toggled.connect(self._sync_hold)
        self._sync_hold()
        br.addWidget(cancel)
        br.addWidget(ok)
        v.addSpacing(4)
        v.addLayout(br)

        # Refused rows have no paths; a locked installation (going with the
        # prefix) is disabled but still gets its size.
        jobs = [(k, p) for k, p in self._paths.items() if p and k in self.sw]
        if jobs:
            # Sizes report through a parentless relay the thread keeps alive,
            # never through the dialog itself: measuring a big game folder
            # outlives a quick click on Remove, and emitting on the destroyed
            # dialog crashed NAGO (segfault). Qt drops the connection when
            # the dialog goes, so late results just vanish.
            relay = _SizeRelay()
            relay.sized.connect(self._on_sized)

            def _work(jobs=jobs, relay=relay):
                for k, ps in jobs:
                    relay.sized.emit(k, sum(_dir_size(p) for p in ps))
            threading.Thread(target=_work, daemon=True).start()

    def _sync_hold(self, *_):
        on = any(cb.isChecked() and (cb.isEnabled() or k == "install")
                 for k, cb in self.sw.items()
                 if k in ("install", "prefix", "backups") and self._paths.get(k))
        if on != self._ok.holdRequired():
            self._ok.setHoldRequired(on)

    def _install_locked(self) -> bool:
        cb = self.sw.get("prefix")
        return bool(self._pfx_has_game and cb is not None and cb.isEnabled()
                    and cb.isChecked())

    def _sync_install(self, *_):
        cb = self.sw.get("install")
        if cb is None or not self.t_install:
            return
        locked = self._install_locked()
        if locked:
            cb.setChecked(True)
        elif not cb.isEnabled():
            cb.setChecked(False)
        cb.setEnabled(not locked)
        cb.setDescription(self._desc("install", getattr(self, "_install_size", None)))

    def _desc(self, key, size) -> str:
        sz = _human_size(size) if size is not None else "…"
        if key == "install":
            if self._install_locked():
                return f"Goes with the Wine prefix · {sz} · {_home_short(self.t_install)}"
            perm = "Deletes permanently · " if not self._install_trash else ""
            inside = f"Inside {self._install_parent}'s folder · " if self._install_parent else ""
            return f"{perm}{inside}{sz} · {_home_short(self.t_install)}"
        paths = self._paths.get(key) or []
        where = _home_short(paths[0]) if len(paths) == 1 else f"{len(paths)} folders"
        if key == "prefix" and self._pfx_has_game:
            what = "utility" if self._is_tool else "game"
            return f"Includes the {what} · {sz} · {where}"
        return f"{sz} · {where}"

    def _on_sized(self, key, n):
        if key == "install":
            self._install_size = int(n)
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
