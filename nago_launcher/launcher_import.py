"""Import games installed by a store launcher that lives in a Utility's prefix.

A launcher (GOG Galaxy, Ubisoft Connect, Rockstar, EA app, Battle.net) records
every game it installs in its prefix's registry. system.reg is plain text, so
this reads it directly: no Wine, and the launcher doesn't need to be running.

Imported games borrow the Utility's prefix: they launch their own exe in
it, and the game brings the launcher up itself when its DRM needs it.
Epic is left out on purpose. Many Epic games need login tokens that only the
launcher passes in, so starting their exe directly fails; Heroic handles Epic.
"""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .db import db_con, db_get_game
from .install_detect import (
    _is_junk_installed_exe, _is_junk_uninstall_name, _REG_ICON_SUFFIX_RE, _REG_VALUE_RE,
    _resolve_gog_info, _translate_wine_path, _WINE_BUILTIN_EXES, _wine_reg_unescape,
)
from .programs import launcher_kind
from .logs import _NAGOLog
from .prefix import resolve_prefix
from .prefix_paths import wine_data_root

LAUNCHER_LABELS = {
    "gog": "GOG Galaxy", "ubisoft": "Ubisoft Connect", "rockstar": "Rockstar",
    "ea": "EA app", "battlenet": "Battle.net",
}

# The launcher's own parts register uninstall entries too; they aren't games.
# Short names must match whole: "origin" alone would hide AC Origins.
_COMPONENT_NAMES = frozenset((
    "origin", "ea app", "battle.net", "gog galaxy", "ubisoft connect", "uplay",
))
_COMPONENT_TOKENS = (
    "social club", "rockstar games launcher", "galaxyclient",
    "easyanticheat", "easy anti-cheat", "battleye",
)

# Registry keys holding installs, relative to HKLM, lower case.
_GOG_KEYS = ("software\\wow6432node\\gog.com\\games\\", "software\\gog.com\\games\\")
_UBI_KEYS = ("software\\wow6432node\\ubisoft\\launcher\\installs\\",
             "software\\ubisoft\\launcher\\installs\\")
_ROCKSTAR_KEYS = ("software\\wow6432node\\rockstar games\\", "software\\rockstar games\\")
_ROCKSTAR_SKIP = ("launcher", "rockstar games social club", "social club")
_UNINSTALL = "\\uninstall\\"

# GTA V's big GTA5.exe expects to be started through PlayGTAV.exe.
_PREFERRED_EXES = ("playgtav.exe",)
# Some stores register the game's own settings launcher (LariLauncher.exe,
# SkyrimSELauncher.exe, REDprelauncher.exe) as the thing to start. NAGO wants
# the game itself. These games ship two builds: use the one their launcher
# starts by default (BG3: Vulkan, not DX11. Witcher 3: DX12, not DX11).
_DEFAULT_BUILDS = ("bin/bg3.exe", "bin/x64_dx12/witcher3.exe")
# Folders deeper than this aren't searched for the game's exe (Unreal puts it
# at Game/Binaries/Win64, three below the install folder).
_EXE_DEPTH = 3


def _read_registry(pfx) -> dict:
    """{key lower: {value name: text}} for the install keys of system.reg.
    String values only. Never raises: an unreadable file gives {}."""
    out: dict = {}
    try:
        reg = wine_data_root(pfx) / "system.reg"
        with reg.open("r", encoding="utf-8", errors="replace") as fh:
            cur = None
            for line in fh:
                line = line.rstrip("\n")
                if line.startswith("["):
                    key = line[1:].split("]", 1)[0].replace("\\\\", "\\").lower()
                    want = (_UNINSTALL in key or key.startswith(_GOG_KEYS + _UBI_KEYS
                                                                 + _ROCKSTAR_KEYS))
                    cur = out.setdefault(key, {}) if want else None
                    continue
                if cur is None:
                    continue
                m = _REG_VALUE_RE.match(line)
                if m:
                    cur[m.group(1).lower()] = _wine_reg_unescape(m.group(2))
    except OSError:
        pass
    return out


def _child(key: str, roots) -> str:
    """The direct child name of one of `roots`, or '' for anything else."""
    for root in roots:
        if key.startswith(root):
            rest = key[len(root):]
            return rest if rest and "\\" not in rest else ""
    return ""


def _folder(win_path: str, pfx) -> str:
    """A registry folder as a real directory, or ''. Ubisoft writes
    forward slashes and a trailing one: both are fine for the translation."""
    win_path = (win_path or "").strip().strip('"').replace("/", "\\").rstrip("\\")
    host = _translate_wine_path(win_path, pfx) if win_path else ""
    return host if host and Path(host).is_dir() else ""


def _candidates(pfx, own_exe: str = "") -> list:
    """[{name, install_dir, exe_hint, gog}] from the registry, one per folder.
    Launcher-specific keys first (better names), then uninstall entries."""
    reg = _read_registry(pfx)
    found, seen = [], set()
    try:
        own = os.path.realpath(own_exe) if own_exe else ""
    except OSError:
        own = ""

    def add(name, win_folder, exe_hint="", gog_id="", launcher_key=""):
        folder = _folder(win_folder, pfx)
        name = " ".join((name or "").split())
        if not folder or not name:
            return
        real = os.path.realpath(folder)
        # The launcher's own install folder (or one above it) isn't a game.
        if real in seen or (own and (own + "/").startswith(real.rstrip("/") + "/")):
            return
        low = name.lower()
        if (_is_junk_uninstall_name(name) or low in _COMPONENT_NAMES
                or any(t in low for t in _COMPONENT_TOKENS)):
            return
        seen.add(real)
        found.append({"name": name, "install_dir": folder, "exe_hint": exe_hint,
                      "gog_id": gog_id, "launcher_key": launcher_key})

    uninstall_names = {}
    for key, vals in reg.items():
        i = key.find(_UNINSTALL)
        if i != -1 and vals.get("displayname"):
            uninstall_names[key[i + len(_UNINSTALL):]] = vals["displayname"]

    for key, vals in sorted(reg.items()):
        if gid := _child(key, _GOG_KEYS):
            if (vals.get("dependson") or "").strip():
                continue    # DLC: rides along with its game
            add(vals.get("gamename") or vals.get("startmenu"), vals.get("path"),
                vals.get("exe"), gog_id=gid)
        elif (uid := _child(key, _UBI_KEYS)):
            dir_ = vals.get("installdir", "")
            name = (uninstall_names.get(f"uplay install {uid}")
                    or Path(dir_.replace("\\", "/").rstrip("/")).name)
            add(name, dir_, launcher_key="ubisoft:" + uid)
        elif (title := _child(key, _ROCKSTAR_KEYS)):
            if title not in _ROCKSTAR_SKIP and vals.get("installfolder"):
                # The key is lower-cased here; the folder keeps its real case.
                folder = vals["installfolder"]
                add(Path(folder.replace("\\", "/").rstrip("/")).name, folder, launcher_key="rockstar:" + title)
    for key, vals in sorted(reg.items()):
        if _UNINSTALL in key and vals.get("installlocation"):
            add(vals.get("displayname"), vals["installlocation"], vals.get("displayicon", ""))
    return found


def _exe_ok(path: Path, folder: Path) -> bool:
    try:
        rel = str(path.relative_to(folder))
    except ValueError:
        return False
    return (path.suffix.lower() == ".exe" and path.name.lower() not in _WINE_BUILTIN_EXES
            and not _is_junk_installed_exe(rel) and path.is_file())


def _game_behind_launcher(folder: Path, launcher: Path) -> str:
    """The game's own exe when `launcher` only starts it, or '' if unsure.

    The known default builds, then another game entry in the GOG manifest,
    then the biggest exe that isn't a launcher. That last one must be bigger
    than the launcher, otherwise it's probably a small tool."""
    def usable(p):
        return "launcher" not in p.name.lower() and _exe_ok(p, folder)

    for rel in _DEFAULT_BUILDS:
        if usable(folder / rel):
            return str(folder / rel)
    for info in sorted(folder.glob("goggame-*.info")):
        try:
            data = json.loads(info.read_text(encoding="utf-8-sig", errors="replace"))
            if str(data.get("gameId")) != str(data.get("rootGameId")):
                continue    # DLC
            for task in data.get("playTasks") or []:
                if task.get("type") == "FileTask" and task.get("category") == "game":
                    p = folder / str(task.get("path") or "").replace("\\", "/").lstrip("/")
                    if usable(p):
                        return str(p)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    best = None
    try:
        best = (launcher.stat().st_size, "")
        for root, dirs, files in os.walk(folder):
            if len(Path(root).relative_to(folder).parts) >= _EXE_DEPTH:
                dirs[:] = []
            dirs.sort()
            for f in sorted(files):
                p = Path(root) / f
                if usable(p) and p.stat().st_size > best[0]:
                    best = (p.stat().st_size, str(p))
    except OSError:
        pass
    return best[1] if best else ""


def pick_game_exe(install_dir: str, exe_hint: str = "", pfx=None) -> str:
    """The exe to start: the registered one, or the game behind it when
    that is only the game's own launcher."""
    return _skip_launcher(install_dir, _registered_exe(install_dir, exe_hint, pfx))


def _skip_launcher(install_dir: str, exe: str) -> str:
    if exe and "launcher" in Path(exe).name.lower():
        return _game_behind_launcher(Path(install_dir), Path(exe)) or exe
    return exe


def _registered_exe(install_dir: str, exe_hint: str = "", pfx=None) -> str:
    """The exe the store would start, or ''.

    1. A GOG manifest's primary task.
    2. The registry's own exe (GOG exe value, uninstall DisplayIcon) if it's
       a real program in the folder, not an uninstaller.
    3. PlayGTAV.exe-style starters that must be used over the bigger exe.
    4. Otherwise the shallowest folder with a program wins, and the biggest
       exe there: games dwarf their helpers and crash reporters."""
    folder = Path(install_dir)
    gog_exe, _name = _resolve_gog_info(install_dir)
    if gog_exe:
        return gog_exe
    hint = (exe_hint or "").strip().strip('"')
    m = _REG_ICON_SUFFIX_RE.match(hint)
    if m:
        hint = m.group(1)
    if hint.lower().endswith(".exe"):
        host = _translate_wine_path(hint, pfx) if (pfx and len(hint) > 1 and hint[1] == ":") \
            else str(folder / hint.replace("\\", "/"))
        if host and _exe_ok(Path(host), folder):
            return host
    best = None
    for root, dirs, files in os.walk(folder):
        depth = len(Path(root).relative_to(folder).parts)
        if depth >= _EXE_DEPTH:
            dirs[:] = []
        dirs.sort()
        for f in files:
            p = Path(root) / f
            if f.lower() in _PREFERRED_EXES and _exe_ok(p, folder):
                return str(p)
            if not f.lower().endswith(".exe") or not _exe_ok(p, folder):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            key = (depth, -size)
            if best is None or key < best[0]:
                best = (key, str(p))
    return best[1] if best else ""


def launcher_utilities() -> list:
    """Utilities recognised as launchers, with a usable prefix:
    [{id, name, kind, prefix, proton_path, exe_path, icon_path, count}]."""
    rows = []
    try:
        with closing(db_con()) as con:
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM games WHERE is_tool=1 AND game_type='proton' "
                "ORDER BY name COLLATE NOCASE")]
    except Exception as e:
        _NAGOLog.session(f"[warn] launcher import: could not read Utilities: {e}")
        return []
    out = []
    for row in rows:
        kind = launcher_kind(row.get("exe_path") or "")
        if not kind:
            continue
        try:
            pfx = str(resolve_prefix(row, persist=False))
        except Exception:
            continue
        if not (wine_data_root(pfx) / "system.reg").is_file():
            continue
        out.append({"id": row["id"], "name": row.get("name") or LAUNCHER_LABELS[kind],
                    "kind": kind, "prefix": pfx,
                    "proton_path": (row.get("proton_path") or "").strip(),
                    "exe_path": row.get("exe_path") or "",
                    "icon_path": row.get("icon_path") or "",
                    "count": len(_candidates(pfx, row.get("exe_path") or ""))})
    return out


def find_launcher_games(util: dict) -> list:
    """The games for one entry of launcher_utilities(), in the same dict
    shape as the other GOG-combo imports, plus what saving needs to borrow
    the Utility's prefix."""
    games = []
    root = wine_data_root(util["prefix"])
    prefix_identity = _identity(root)
    drive_identity = _identity(root / "drive_c")
    launcher_identity = _identity(util.get("exe_path"))
    for c in _candidates(util["prefix"], util.get("exe_path", "")):
        registered = _registered_exe(c["install_dir"], c["exe_hint"], util["prefix"])
        exe = _skip_launcher(c["install_dir"], registered)
        gog = c["gog_id"] or bool(_resolve_gog_info(c["install_dir"])[0])
        games.append({
            "name": c["name"], "exe_path": exe,
            # Imports made before NAGO skipped launchers saved this one.
            "registered_exe": registered,
            "install_dir": c["install_dir"],
            "source": Path(exe).name if exe else "exe not found",
            # GOG games keep NAGO's GOG type (direct launch, comet); the rest
            # run as Proton games in the launcher's prefix.
            "game_type": "gog" if gog else "proton",
            "gog_id": c["gog_id"] if c["gog_id"].isdecimal() else "",
            "launcher_key": c["launcher_key"],
            "utility_exe": util.get("exe_path", ""),
            "utility_identity": prefix_identity,
            "drive_identity": drive_identity,
            "launcher_identity": launcher_identity,
            "game_identity": _identity(exe),
            "utility_id": util["id"], "utility_prefix": util["prefix"],
            "utility_proton": util.get("proton_path", ""),
        })
    games.sort(key=lambda g: g["name"].lower())
    return games


def _identity(path):
    if path:
        try:
            st = os.stat(path)
            return st.st_dev, st.st_ino
        except OSError:
            pass
    return None


def verify_import(pick, con=None):
    """Reject stale selections even when a replacement uses the same path."""
    from .prefix import PrefixLookupError
    try:
        row = db_get_game(pick["utility_id"], con=con)
        if row and row["is_tool"] and row["game_type"] == "proton":
            prefix = resolve_prefix(row, persist=False)
            root = wine_data_root(prefix)
            if (str(prefix) == pick["utility_prefix"] and row["exe_path"] == pick["utility_exe"]
                    and (root / "system.reg").is_file() and (root / "drive_c").is_dir()
                    and all(pick.get(key) and _identity(path) == tuple(pick[key])
                            for key, path in (("utility_identity", root),
                                              ("drive_identity", root / "drive_c"),
                                              ("launcher_identity", row["exe_path"]),
                                              ("game_identity", pick["exe_path"])))):
                return
    except (OSError, sqlite3.Error, PrefixLookupError):
        pass
    raise OSError("The launcher, its prefix or the game changed. Reopen Add Game and select it again.")
