"""Library discovery and import: Steam, GOG (Heroic, Lutris, Minigalaxy), NW.js detection."""

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

from .common import _requests, NAGO_HOME, XDG_DATA
from .logs import _NAGOLog
from .processes import find_steam_libraries


# Known Steam tool/runtime appids — built once at module level, never per-call.
_STEAM_TOOL_APPIDS: frozenset[str] = frozenset({
    "228980",   # Steamworks Common Redistributables
    "1391110",  # Steam Linux Runtime 2.0 (soldier)
    "1628350",  # Steam Linux Runtime 3.0 (sniper)
    "1070560",  # Steam Linux Runtime 1.0 (scout)
    "1493710",  # Proton Experimental
    "961940",   # Proton 4.2
    "858280",   # Proton 3.7-8
    "930400",   # Proton 3.16-9
    "996510",   # Proton 4.11
    "1054830",  # Proton 5.0
    "1113280",  # Proton 5.13
    "1245040",  # Proton 6.3
    "1420170",  # Proton 7.0
    "1887720",  # Proton 8.0
    "2348590",  # Proton 9.0
    "2805730",  # Proton 10.0
    "1391050",  # Steamworks SDK Redist
    "250820",   # SteamVR
    "323910",   # Steam Audio
    "375360",   # Steam Music Player
})


def _is_steam_tool_or_runtime(name: str, appid: str) -> bool:
    """Return True if a Steam appmanifest looks like a tool/runtime/redistributable rather than a game."""
    if appid in _STEAM_TOOL_APPIDS:
        return True
    # Name-based filters for anything we don't have an appid for
    name_lower = name.lower().strip()
    name_patterns = [
        "steamworks",
        "steam linux runtime",   # catches all version suffixes (1.0/2.0/3.0/4.0/scout/soldier/sniper…)
        "steam runtime",
        "steamvr",
        "steam audio",
        "proton ",       # "Proton 8.0", "Proton Experimental", "Proton Hotfix" etc.
        "proton-",       # "Proton-GE", "Proton-tkg"
        "proton easyanticheat",
        "proton battleye",
    ]
    for p in name_patterns:
        if name_lower.startswith(p):
            return True
    if name_lower == "proton":
        return True
    # Dedicated servers — almost never what the user wants to launch from a launcher
    if "dedicated server" in name_lower:
        return True
    return False


def find_steam_games() -> list[dict]:
    """
    Scan all detected Steam libraries for installed games.
    Returns list of {appid, name, library} dicts, sorted by name.
    """
    games: list[dict] = []
    seen_appids: set[str] = set()

    name_re   = re.compile(r'^\s*"name"\s+"(.+)"\s*$')
    appid_re  = re.compile(r'^\s*"appid"\s+"(\d+)"\s*$')

    for lib in find_steam_libraries():
        steamapps = lib / "steamapps"
        if not steamapps.exists():
            continue
        for manifest in sorted(steamapps.glob("appmanifest_*.acf")):
            try:
                text = manifest.read_text(errors="ignore")
                appid = None
                name  = None
                for line in text.splitlines():
                    if appid is None:
                        m = appid_re.match(line)
                        if m:
                            appid = m.group(1)
                            continue
                    if name is None:
                        m = name_re.match(line)
                        if m:
                            name = m.group(1)
                    if appid and name:
                        break
                if not appid or not name:
                    continue
                if appid in seen_appids:
                    continue
                if _is_steam_tool_or_runtime(name, appid):
                    continue
                seen_appids.add(appid)
                games.append({
                    "appid":   appid,
                    "name":    name,
                    "library": str(lib),
                })
            except Exception as e:
                _NAGOLog.session(f"[warn] find_steam_games: failed to parse {manifest.name}: {e}")
                continue

    games.sort(key=lambda g: g["name"].lower())
    return games


# ── Exe classifier: installer vs game heuristics ─────────────────────────────

def _classify_exe(path: str) -> str:
    """
    Classify a Windows executable as 'installer', 'game', or 'unknown'.

    Used by the Add Game dialog when the user browses a file in Proton Install
    mode — if we're confident it's a game, we silently flip to Browse mode.
    If it's a confirmed installer, we stay in Install mode.  Unknown = no-op.

    Priority order (intentional — the exe itself beats folder context):

    Pass 1 — Binary string scan on the selected exe (first 512 KB):
      Installer signals: b'Inno Setup', b'Nullsoft Install', b'InstallShield',
                         b'WixBurn', b'WiX Toolset', b'Setup Factory',
                         b'NSIS Error', b'InstallAware'
      → returns 'installer' immediately on first match.
      Game engine signals: b'UnityPlayer', b'Unreal Engine', b'GameAssembly',
                           b'steam_api', b'FMOD Studio', b'Wwise', b'RenPy',
                           b'RPG Maker', b'Kirikiri'
      → returns 'game' immediately on first match.

      Installer strings run first — if an installer bundles game assets and
      both signals are present, the installer wins. This handles the case
      where a setup.exe sits in the same folder as already-installed game
      files from a previous install.

    Pass 2 — Sibling file scan (no file read, just os.listdir):
      Only reached if Pass 1 found no installer strings.
      Game signals: store DLLs, known engine DLLs, store breadcrumb files,
                    game archive extensions.
      → returns 'game' on first match.

    Returns 'unknown' if neither pass fires.
    """
    try:
        p = Path(path)
        if not p.is_file():
            return "unknown"

        # .msi is definitionally an installer — the binary signature scan
        # below can't see it (OLE compound format, no packer strings), and
        # the Run-in-Prefix file filter allows picking one.
        if p.suffix.lower() == ".msi":
            return "installer"

        # ── Pass 1: binary string scan on the exe itself (first 512 KB) ──
        _INSTALLER_SIGS = [
            b"Inno Setup",
            b"Nullsoft Install",
            b"InstallShield",
            b"WixBurn",
            b"WiX Toolset",
            b"Setup Factory",
            b"NSIS Error",
            b"InstallAware",
        ]
        _GAME_SIGS = [
            b"UnityPlayer",
            b"Unreal Engine",
            b"GameAssembly",
            b"steam_api",
            b"FMOD Studio",
            b"Wwise",
            b"RenPy",
            b"RPG Maker",
            b"Kirikiri",
        ]
        try:
            with open(path, "rb") as fh:
                blob = fh.read(524288)  # 512 KB
            for sig in _INSTALLER_SIGS:
                if sig in blob:
                    return "installer"
            for sig in _GAME_SIGS:
                if sig in blob:
                    return "game"
        except OSError:
            pass

        # ── Pass 2: sibling files in the same directory ───────────────────
        _GAME_DLLS = {
            "steam_api.dll", "steam_api64.dll",
            "unityplayer.dll", "gameassembly.dll",
            "d3d11.dll", "d3d12.dll", "opengl32.dll", "vulkan-1.dll",
            "xinput1_3.dll", "xinput1_4.dll", "xinput9_1_0.dll",
            "dsound.dll", "dinput8.dll",
            "galaxy64.dll", "galaxy.dll",                # GOG Galaxy DRM
            "uplay_r1.dll", "uplay_r164.dll",            # Ubisoft Connect
            "uplay_r1_loader.dll", "uplay_r1_loader64.dll",
        }
        _GAME_EXTS = {".pak", ".uasset", ".xp3", ".npa", ".ypf"}
        try:
            siblings = {f.lower() for f in os.listdir(p.parent)}
            if siblings & _GAME_DLLS:
                return "game"
            # GOG breadcrumb files: goggame-<id>.info or goggame-<id>.id
            if any(s.startswith("goggame-") for s in siblings):
                return "game"
            # Epic Games Store: .egstore folder present
            if ".egstore" in siblings:
                return "game"
            # Game archive extensions
            for sib in siblings:
                if any(sib.endswith(ext) for ext in _GAME_EXTS):
                    return "game"
            # xinput variants not already in the set
            if any(s.startswith("xinput") and s.endswith(".dll") for s in siblings):
                return "game"
        except OSError:
            pass

        # ── Pass 3: filename lean — weakest signal, only upgrades 'unknown' ──
        # Exotic installer tech the signature list misses is still almost
        # always NAMED setup/install. Binary evidence (Passes 1-2) always
        # wins over the name; 'unins' is excluded so uninstallers don't
        # count as installers.
        n = p.name.lower()
        if ("setup" in n or "install" in n) and not n.startswith("unins"):
            return "installer"

        return "unknown"

    except Exception:
        return "unknown"


# ── GOG library scanners (Heroic + Lutris) ────────────────────────────────────

def scan_install_dir_for_store(exe_path: str, *, local_only=False) -> dict:
    """
    Given a path to a game executable, walk up the directory tree looking for
    store breadcrumb files.  Checks the exe's directory plus up to 3 levels
    above it (4 directories total), then stops.  Returns a dict:
        { "store": "gog"|"egs"|"", "name": "<title or ''>" }

    GOG:  leaves goggame-<id>.info  — JSON with "gameId" and "gameName"
    Epic: leaves .egstore/<hash>.mancpn — JSON with "DisplayName"
    Everything else: returns empty store + empty name.
    """
    if not exe_path:
        return {"store": "", "name": "", "store_id": ""}

    current = Path(exe_path).parent
    for _ in range(4):  # exe dir + 3 levels up
        if not current.is_dir():
            break

        # ── GOG: goggame-<id>.info ────────────────────────────────────────
        for info_file in sorted(current.glob("goggame-*.info")):
            try:
                data = json.loads(info_file.read_text(encoding="utf-8-sig"))
                game_id = str(data.get("gameId") or "").strip()
                root_id = str(data.get("rootGameId") or "").strip()
                if root_id and root_id != game_id:
                    continue
                game_name = (data.get("gameName") or "").strip()
                if not game_name and game_id and not local_only:
                    game_name = _resolve_gog_title(game_id)
                if game_name or game_id:
                    return {"store": "gog", "name": game_name, "store_id": game_id}
            except Exception as e:
                _NAGOLog.session(f"[warn] scan_install_dir_for_store: failed to parse {info_file.name}: {e}")
                continue
        egstore = current / ".egstore"
        if egstore.is_dir():
            for mancpn in egstore.glob("*.mancpn"):
                try:
                    data = json.loads(mancpn.read_text(errors="ignore"))
                    name = (data.get("DisplayName") or "").strip()
                    return {"store": "egs", "name": name, "store_id": ""}
                except Exception as e:
                    _NAGOLog.session(f"[warn] scan_install_dir_for_store: failed to parse {mancpn.name}: {e}")
                    continue
        if current.parent == current:
            break  # filesystem root
        current = current.parent

    return {"store": "", "name": "", "store_id": ""}


def steam_appid_from_exe_path(exe_path: str) -> str:
    """Given a path to an exe inside a Steam library, return the owning Steam
    appid, or '' if the path is not under a recognized steamapps/common install.

    Mechanics: Steam leaves no breadcrumb in the game's own folder. Instead we
    locate the 'steamapps/common/<installdir>' segment in the path, take the
    <installdir> folder name, then scan that library's appmanifest_*.acf files
    for the one whose 'installdir' value matches. The matching manifest's
    filename (appmanifest_<appid>.acf) yields the appid.

    Returns '' when the path isn't under steamapps/common, or when no manifest
    in that library claims the install folder — e.g. a pirated/manually-dropped
    game that isn't in the user's real Steam library. Callers treat '' as
    'not a legit Steam game' and fall back to Proton.
    """
    if not exe_path:
        return ""
    try:
        parts = Path(exe_path).parts
    except Exception:
        return ""
    # Find the 'steamapps' / 'common' adjacent pair, case-insensitively.
    lower = [p.lower() for p in parts]
    common_idx = -1
    for i in range(len(lower) - 1):
        if lower[i] == "steamapps" and lower[i + 1] == "common":
            common_idx = i + 1
            break
    if common_idx < 0 or common_idx + 1 >= len(parts):
        return ""  # not under steamapps/common, or nothing after 'common'

    install_folder = parts[common_idx + 1]          # the dir right under common/
    # Library root = everything up to and including 'steamapps'.
    steamapps_dir = Path(*parts[: common_idx])      # .../steamapps
    if not steamapps_dir.is_dir():
        return ""

    installdir_re = re.compile(r'^\s*"installdir"\s+"(.+)"\s*$')
    appid_re      = re.compile(r"appmanifest_(\d+)\.acf$")
    for manifest in sorted(steamapps_dir.glob("appmanifest_*.acf")):
        try:
            for line in manifest.read_text(errors="ignore").splitlines():
                m = installdir_re.match(line)
                if m and m.group(1).strip().lower() == install_folder.lower():
                    am = appid_re.search(manifest.name)
                    if am:
                        return am.group(1)
                    break
        except Exception as e:
            _NAGOLog.session(
                f"[warn] steam_appid_from_exe_path: failed to parse {manifest.name}: {e}"
            )
            continue
    return ""


def resolve_gog_id(game: dict) -> str:
    """Return the effective GOG ID for a game, preferring a LIVE scan of the current
    exe path over the stored value.

    The backup/restore buttons live inside the Edit window, so we can't rely on a
    save-close-reopen cycle to refresh a stored ID — and a stored ID can go stale if
    the install moved. So we re-read goggame-<id>.info from the live exe path at the
    moment it's needed; only if that scan finds nothing do we fall back to the value
    persisted in the DB (which is itself just a cached scan from the last save).

    Returns '' for non-GOG games or when no ID can be determined (callers then fall
    back to name matching, which is the safe degradation).
    """
    if game.get("game_type") != "gog" and not game.get("gog_id"):
        return ""
    exe = (game.get("exe_path") or "").strip()
    if exe:
        try:
            live = scan_install_dir_for_store(exe).get("store_id", "")
            if live:
                return live
        except Exception:
            pass
    return (game.get("gog_id") or "").strip()


def _heroic_library_paths() -> list[Path]:
    """Return candidate Heroic config directories (native + Flatpak). The
    native one honours XDG_CONFIG_HOME; the Flatpak one is fixed by Flatpak."""
    _cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return [
        _cfg / "heroic",
        Path.home() / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic",
    ]


def _xdg_desktop_entry_exists(desktop_ids: list[str]) -> bool:
    """True if any of the given .desktop filenames exists in a standard
    application directory — XDG_DATA_HOME/applications, each
    XDG_DATA_DIRS/applications, or the Flatpak export dirs (user + system).

    Cheap: direct existence checks on known filenames, no globbing. Catches
    native packages, Flatpak (exported .desktop), and *integrated* AppImages.
    A bare, un-integrated AppImage drops no entry and can't be detected here."""
    app_dirs: list[Path] = [XDG_DATA / "applications"]
    _data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for _d in _data_dirs.split(":"):
        if _d.strip():
            app_dirs.append(Path(_d.strip()) / "applications")
    # Flatpak exports (user + system) — flatpak drops .desktop files here.
    app_dirs.append(XDG_DATA / "flatpak" / "exports" / "share" / "applications")
    app_dirs.append(Path("/var/lib/flatpak/exports/share/applications"))
    for _dir in app_dirs:
        for _did in desktop_ids:
            try:
                if (_dir / _did).exists():
                    return True
            except Exception:
                continue
    return False


def _app_present(binary: str, desktop_ids: list[str]) -> bool:
    """True if an application is installed *right now* — its binary is on
    PATH (native packages, pip console scripts), or a launcher .desktop entry
    exists (Flatpak export, packaged entry, integrated AppImage).

    Deliberately does NOT treat a leftover config/data dir as proof of
    installation: those survive an uninstall and caused false positives
    (e.g. an import button staying enabled after the launcher was removed)."""
    if shutil.which(binary):
        return True
    return _xdg_desktop_entry_exists(desktop_ids)


def _is_steam_installed() -> bool:
    """Gate for the Add-flow Import-source button: Steam installed *and* a
    library present. AND'd so a leftover library after uninstall can't
    enable the button on its own."""
    return _app_present(
        "steam", ["steam.desktop", "com.valvesoftware.Steam.desktop"]
    ) and bool(find_steam_libraries())


def _is_heroic_installed() -> bool:
    """Gate for the Add-flow Import-source button: Heroic installed *and* its
    config/library dir present. A bare un-integrated AppImage can't be
    detected (no binary/desktop entry) — only native, Flatpak, and
    integrated-AppImage installs are."""
    return _app_present(
        "heroic", ["com.heroicgameslauncher.hgl.desktop", "heroic.desktop"]
    ) and any(p.exists() for p in _heroic_library_paths())


def _is_lutris_installed() -> bool:
    """Gate for the Add-flow Import-source button: Lutris installed *and* its
    data/library dir present. AND'd so leftover ~/.local/share/lutris after an
    uninstall can't keep the button enabled."""
    return _app_present(
        "lutris", ["net.lutris.Lutris.desktop", "lutris.desktop"]
    ) and any(p.exists() for p in _lutris_library_paths())


def _gog_resolve_exe(install_dir: str, game_id: str = "") -> str:
    """Resolve the primary game executable inside a GOG install folder.

    GOG installs don't always record the launch exe in the launcher's own
    config — Minigalaxy never does, and Heroic occasionally doesn't either.
    But the install folder itself carries the answer the same way GOG Galaxy
    reads it. Resolution order mirrors how Minigalaxy/Galaxy locate the target:
      1. goggame-<id>.info  →  playTasks[isPrimary].path   (authoritative)
      2. native Linux        →  start.sh at the root
      3. a 'Launch <Game>.lnk' shortcut
      4. first non-blacklisted .exe (skips uninstallers / crash handlers)
    Returns an absolute path, or "" if nothing usable is found.
    """
    try:
        root = Path(install_dir)
    except Exception:
        return ""
    if not install_dir or not root.is_dir():
        return ""

    names = {p.name for p in root.iterdir()}

    # 2 first, but only for genuine native installs: a Windows install also
    # ships unins000.exe, in which case start.sh (if any) is not the target.
    if "unins000.exe" not in names and "start.sh" in names:
        return str(root / "start.sh")

    # 1. goggame-<id>.info primary play task — the reliable signal for Windows
    #    installs (and the one Minigalaxy itself reads at launch).
    info_files: list[Path] = []
    if game_id:
        p = root / f"goggame-{game_id}.info"
        if p.exists():
            info_files.append(p)
    if not info_files:
        info_files = sorted(root.glob("goggame-*.info"))
    for info_file in info_files:
        try:
            info = json.loads(info_file.read_text(encoding="utf-8-sig"))
            if info.get("rootGameId") and str(info["rootGameId"]) != str(info.get("gameId")):
                continue
        except Exception:
            continue
        for task in info.get("playTasks", []):
            if not task.get("isPrimary"):
                continue
            rel = (task.get("path") or "").strip().replace("\\", "/")
            if not rel:
                continue
            cand = root / rel
            if cand.exists():
                return str(cand)

    # 3. 'Launch <Game>.lnk' shortcut.
    for p in sorted(root.glob("*.lnk")):
        if p.name.lower().startswith("launch "):
            return str(p)

    # 4. First non-blacklisted .exe.
    _ignore = {"unins000.exe", "unitycrashhandler64.exe",
               "unitycrashhandler32.exe"}
    for exe_p in sorted(root.glob("*.exe")):
        if exe_p.name.lower() in _ignore:
            continue
        return str(exe_p)
    return ""


def detect_nwjs_engine(exe_path: str) -> str:
    """Return "mv", "mz" or "" for the folder holding exe_path.

    RPG Maker MV and MZ ship as NW.js apps: the Windows build is nw.exe
    renamed, sitting beside a package.json and the game data. The same data
    runs unmodified on a Linux NW.js binary — `nw <gamedir>` — which is
    markedly faster than the same game under Wine and needs no prefix at all.

    Detection is structural, not name-based, because the exe is renamed per
    game (Game.exe, nw.exe, <Title>.exe are all in the wild):
      • package.json must sit beside the exe — that is what nw loads
      • MV keeps the game under www/ ; MZ is flat, with js/ and data/

    Returns "" for anything else, including RPG Maker XP/VX/VX Ace, which are
    Ruby/RGSS and need mkxp-z rather than NW.js — a different feature.

    Deliberately does NOT read package.json. A malformed or minified one
    would raise, and every signal needed is in the directory listing.
    """
    try:
        return detect_nwjs_engine_dir(str(Path(exe_path).parent))
    except Exception:
        return ""


def detect_nwjs_engine_dir(root_dir: str) -> str:
    """Same test as detect_nwjs_engine, against a directory rather than an
    executable inside it.

    Needed because a converted entry no longer points at the game's exe:
    exe_path becomes the NW.js binary and the game directory survives only as
    the first token of launch_args. The Edit dialog therefore has no exe to
    take .parent of, and asks about the directory directly.
    """
    try:
        root = Path(root_dir)
        if not (root / "package.json").is_file():
            return ""
        if (root / "www").is_dir():
            return "mv"
        if (root / "js").is_dir() and (root / "data").is_dir():
            return "mz"
    except Exception:
        pass
    return ""


def nwjs_runtime_ok(nw_bin: str) -> bool:
    """True when the configured NW.js runtime is usable right now.

    Checked at launch, not only at save: the user can clear the path in
    Settings, move the folder, or delete the runtime long after ticking the
    box on a game. Every caller treats False as "fall back to Proton", so a
    stale flag degrades to the normal launch instead of failing.
    """
    try:
        return bool(nw_bin) and Path(nw_bin).is_file() and os.access(nw_bin, os.X_OK)
    except Exception:
        return False


def nwjs_launch_cmd(exe_path: str, nw_bin: str, user_args: list[str] | None = None) -> list[str]:
    """argv that runs an NW.js game through the runtime.

    Non-destructive by design. The usual community method copies the Linux
    NW.js over the game's own files; NAGO instead keeps ONE runtime wherever
    the user pointed it and passes the game directory as an argument, so the
    game folder is never written to and one runtime serves every game.

    --user-data-dir is not optional. NW.js derives its profile directory from
    "name" in package.json, and RPG Maker resets that to a per-ENGINE default
    on deploy (KADOKAWA/RPGMV for MV, rmmz-game for MZ), so every MZ game on
    the system would otherwise share ~/.config/rmmz-game — cross-contaminated
    settings plus "profile is from a newer version of NW.js" warnings when the
    runtime version moves. Pointing it inside the game folder makes it unique
    by construction, needs no slug bookkeeping, and puts it beside the game's
    own www/save (MV) or save/ (MZ) so one backup covers both.

    The user's own launch_args are appended AFTER NW.js's, so nothing the user
    typed is displaced and NW.js still receives the game directory first.
    """
    _root = str(Path(exe_path).parent)
    return [nw_bin, _root, f"--user-data-dir={_root}/nwjs-profile", *(user_args or [])]


def nwjs_pin_session_auth(env: dict) -> None:
    """Keep the desktop session reachable when the user's env vars redirect
    HOME for an NW.js game. Creates nothing and never changes HOME itself —
    the user's own HOME= is merged afterwards and is what takes effect.

    Why a user would set HOME: some games ship a plugin that saves to the home
    directory via os.homedir() (SavesInUserDir.js is the common one), and
    Node's os.homedir() returns $HOME when set (verified). Under Proton that
    lands inside the Wine prefix; through native NW.js it lands in the real
    home — measured on id 227 as four loose .SotS*.rmmzsave files in ~/.
    Stock RPG Maker saves are unaffected: they resolve from
    dirname(process.mainModule.filename), which NW.js sets to the game's own
    entry point (verified on hardware with a probe app).

    What moving HOME would otherwise break, so it's pinned to the REAL file:
      • XAUTHORITY — when unset, Xlib looks for $HOME/.Xauthority, so an X11
        (XWayland) connection would fail and the window never opens.
      • PULSE_COOKIE — when unset, libpulse looks under $HOME/.config/pulse.
        PipeWire doesn't enforce it; stock PulseAudio can, silently (no sound).
    Each only when the session hasn't already exported it and the file
    exists — a no-op on most modern desktops. Wayland, D-Bus and the audio
    socket go through XDG_RUNTIME_DIR, not HOME, so they need nothing.

    NAGO deliberately does not redirect HOME on its own: that would mean
    creating a folder per game, which the user ruled out."""
    real_home = env.get("HOME") or str(Path.home())
    if not env.get("XAUTHORITY"):
        _xa = Path(real_home) / ".Xauthority"
        if _xa.is_file():
            env["XAUTHORITY"] = str(_xa)
    if not env.get("PULSE_COOKIE"):
        for _pc in (Path(real_home) / ".config" / "pulse" / "cookie",
                    Path(real_home) / ".pulse-cookie"):
            if _pc.is_file():
                env["PULSE_COOKIE"] = str(_pc)
                break

def _minigalaxy_install_dirs() -> list[Path]:
    """GOG library roots Minigalaxy installs into.

    Default is ~/GOG Games; a user-overridden 'install_dir' from Minigalaxy's
    config.json (native or Flatpak) is preferred when present. All derived
    dynamically — no hardcoded usernames or DE assumptions.
    """
    roots: list[Path] = []
    cfg_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    cfg_candidates = [
        cfg_home / "minigalaxy" / "config.json",
        Path.home() / ".var" / "app" / "io.github.sharkwouter.Minigalaxy"
        / "config" / "minigalaxy" / "config.json",
    ]
    for cfg in cfg_candidates:
        try:
            if cfg.exists():
                data = json.loads(cfg.read_text(errors="ignore"))
                d = (data.get("install_dir") or "").strip()
                if d:
                    p = Path(d).expanduser()
                    if p not in roots:
                        roots.append(p)
        except Exception as e:
            _NAGOLog.session(f"[warn] _minigalaxy_install_dirs: {cfg}: {e}")
    default = Path.home() / "GOG Games"
    if default not in roots:
        roots.append(default)
    return roots


def _is_minigalaxy_installed() -> bool:
    """Gate for the Add-flow Import-source button: Minigalaxy installed *and*
    a GOG library/config present.

    App presence is the binary on PATH or the Flatpak/native .desktop entry —
    a leftover ~/.config/minigalaxy dir or a stray populated ~/GOG Games folder
    is NOT proof on its own (both survive uninstall). Library/config is the
    config dir or a non-empty install root. Both halves required."""
    if not _app_present(
        "minigalaxy",
        ["io.github.sharkwouter.Minigalaxy.desktop", "minigalaxy.desktop"],
    ):
        return False
    cfg_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    if (cfg_home / "minigalaxy").exists():
        return True
    if (Path.home() / ".var" / "app" / "io.github.sharkwouter.Minigalaxy").exists():
        return True
    for _root in _minigalaxy_install_dirs():
        try:
            if _root.is_dir() and any(_root.iterdir()):
                return True
        except Exception:
            continue
    return False


# Cache file for GOG product ID → title lookups so we only hit the API once per ID.
_GOG_TITLE_CACHE_PATH = NAGO_HOME / "gog_title_cache.json"
_gog_title_cache: dict[str, str] | None = None  # None = not loaded yet


def _load_gog_title_cache() -> dict[str, str]:
    global _gog_title_cache
    if _gog_title_cache is not None:
        return _gog_title_cache
    try:
        _gog_title_cache = json.loads(_GOG_TITLE_CACHE_PATH.read_text())
    except Exception:
        _gog_title_cache = {}
    return _gog_title_cache


def _save_gog_title_cache():
    try:
        _GOG_TITLE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _GOG_TITLE_CACHE_PATH.write_text(json.dumps(_gog_title_cache or {}))
    except Exception as e:
        _NAGOLog.session(f"[warn] _save_gog_title_cache: {e}")


def _resolve_gog_title(app_name: str) -> str:
    """
    Resolve a GOG numeric product ID to a human title.
    Order: in-memory cache → disk cache → GOG public API (no auth required).
    Result is cached to disk so subsequent launches are instant.
    Returns empty string on failure so callers can skip the entry.
    """
    cache = _load_gog_title_cache()
    if app_name in cache:
        return cache[app_name]

    # Only attempt network lookup for purely numeric IDs — non-numeric app_names
    # are real slugs and should have been found via library.json already.
    if not app_name.isdigit():
        return ""

    try:
        url = f"https://api.gog.com/products/{app_name}?expand=description"
        r = _requests().get(url, timeout=6)
        if r.status_code == 200:
            data = r.json()
            title = (data.get("title") or "").strip()
            if title:
                cache[app_name] = title
                _save_gog_title_cache()
                return title
    except Exception as e:
        _NAGOLog.session(f"[warn] _resolve_gog_title({app_name}): {e}")
    return ""


def find_gog_games_heroic(*, local_only=False) -> list[dict]:
    """
    Scan Heroic Games Launcher for installed GOG games.
    Returns list of dicts with keys: name, exe_path, install_path, platform,
    source, app_name.

    Heroic stores its library in:
      <heroic_config>/gog_store/library.json   — full account library
      <heroic_config>/gog_store/installed.json — installed subset (has exe paths)

    We join on appName: only return games that are in installed.json,
    using library.json for the display title.
    """
    results: list[dict] = []
    seen: set[str] = set()

    for heroic_cfg in _heroic_library_paths():
        if not heroic_cfg.exists():
            continue
        is_flatpak = "flatpak" in str(heroic_cfg).lower() or ".var" in str(heroic_cfg)

        installed_path = heroic_cfg / "gog_store" / "installed.json"
        library_path   = heroic_cfg / "gog_store" / "library.json"

        if not installed_path.exists():
            continue

        # Build title map from library.json if available.
        # Heroic has changed this format across versions:
        #   v3.x:  { "games": [ { "app_name": "...", "title": "..." }, ... ] }
        #   v2.x:  [ { "app_name": "...", "title": "..." }, ... ]  (plain list)
        #   some:  { "<app_name>": { "title": "..." }, ... }  (object keyed by id)
        title_map: dict[str, str] = {}
        if library_path.exists():
            try:
                lib_data = json.loads(library_path.read_text(errors="ignore"))
                if isinstance(lib_data, list):
                    games_list = lib_data
                elif isinstance(lib_data, dict):
                    # Try "games" array first
                    if "games" in lib_data and isinstance(lib_data["games"], list):
                        games_list = lib_data["games"]
                    else:
                        # Flat object keyed by app_name — values are game dicts
                        games_list = list(lib_data.values())
                else:
                    games_list = []
                for entry in games_list:
                    if not isinstance(entry, dict):
                        continue
                    app_name = (entry.get("app_name") or entry.get("appName") or "").strip()
                    title    = (entry.get("title") or entry.get("name") or "").strip()
                    if app_name and title:
                        title_map[app_name] = title
            except Exception as e:
                _NAGOLog.session(f"[warn] find_gog_games_heroic: failed to parse library.json at {library_path}: {e}")

        try:
            inst_data = json.loads(installed_path.read_text(errors="ignore"))
            # installed.json is either {"installed": [...]} or a plain list
            entries = inst_data.get("installed", inst_data if isinstance(inst_data, list) else [])
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                # Heroic uses "appName" or "app_name"
                app_name = str(entry.get("appName") or entry.get("app_name") or "")
                if not app_name or app_name in seen:
                    continue

                # Only GOG games (runner field may be "gog" or missing for GOG store)
                runner = (entry.get("runner") or "").lower()
                if runner and runner != "gog":
                    continue

                install_path = entry.get("install_path") or entry.get("installPath") or ""
                exe_rel      = entry.get("executable") or entry.get("exe") or ""
                if not install_path:
                    continue

                exe_abs = ""
                if exe_rel:
                    exe_abs = str(Path(install_path) / exe_rel.lstrip("/"))
                else:
                    # Heroic didn't record an executable — resolve it the way GOG
                    # installs are meant to be read (goggame-<id>.info primary play
                    # task, then Launch .lnk / first real .exe) instead of grabbing
                    # the first *.exe, which used to occasionally pick the
                    # uninstaller. app_name is the numeric GOG product id for GOG
                    # games, which lets the resolver find the right goggame info.
                    exe_abs = _gog_resolve_exe(
                        install_path, app_name if app_name.isdigit() else "")

                # Title resolution priority:
                # 1. library.json title_map (most reliable, full GOG title)
                # 2. "title" field directly in installed.json entry (Heroic 2.x+)
                # 3. "name" field in installed.json entry
                # 4. GOG public API lookup by numeric product ID (cached to disk)
                # 5. Skip — no usable title found anywhere
                title = (
                    title_map.get(app_name)
                    or (entry.get("title") or "").strip()
                    or (entry.get("name") or "").strip()
                    or (_load_gog_title_cache().get(app_name) or Path(install_path).name
                        if local_only else _resolve_gog_title(app_name))
                )
                if not title:
                    continue  # nothing worked — skip silently

                seen.add(app_name)
                # exe_path is "" (never the folder) when nothing resolved —
                # a folder saved as the executable only failed at launch;
                # Add now stops with an explanation instead (see _save).
                # No wine_prefix: NAGO always gives the game its own prefix,
                # and the old guess pointed at a folder Heroic doesn't use.
                results.append({
                    "name":         title,
                    "exe_path":     exe_abs if (exe_abs and Path(exe_abs).is_file()) else "",
                    "install_path": install_path,
                    "platform":     (entry.get("platform") or "").lower(),
                    "source":       "Heroic (Flatpak)" if is_flatpak else "Heroic",
                    "app_name":     app_name,
                    "gog_id":       app_name if app_name.isdecimal() else "",
                })
        except Exception as e:
            _NAGOLog.session(f"[warn] find_gog_games_heroic: failed to parse installed.json at {installed_path}: {e}")
            continue

    results.sort(key=lambda g: g["name"].lower())
    return results


def _lutris_library_paths() -> list[Path]:
    """Return candidate Lutris data directories (native + Flatpak)."""
    return [
        XDG_DATA / "lutris",
        Path.home() / ".var" / "app" / "net.lutris.Lutris" / "data" / "lutris",
    ]


def _lutris_yml_dirs(lutris_root: Path) -> list[Path]:
    """Where a Lutris install keeps its per-game .yml files. Lutris 0.5.18+
    keeps them under the data root; older builds under the config dir
    (XDG_CONFIG_HOME/lutris, or the Flatpak's config/lutris)."""
    dirs = [lutris_root / "games"]
    if ".var" in lutris_root.parts:
        dirs.append(Path.home() / ".var" / "app" / "net.lutris.Lutris" / "config" / "lutris" / "games")
    else:
        _cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        dirs.append(_cfg / "lutris" / "games")
    return dirs


def _lutris_yml_fields(yml_path: Path) -> dict:
    """Read the bits NAGO needs from a Lutris game .yml without a YAML
    library: name, and exe/prefix/working_dir from the `game:` section.
    Top-level sections are unindented `key:` lines; values in `game:` are
    indented one level. Returns {} when the file can't be read."""
    try:
        text = yml_path.read_text(errors="ignore")
    except OSError:
        return {}
    out: dict = {}
    section = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace():
            key, _, val = raw.partition(":")
            section = key.strip()
            if section == "name" and val.strip():
                out["name"] = val.strip().strip("'\"")
            continue
        if section != "game":
            continue
        key, _, val = raw.strip().partition(":")
        key = key.strip()
        if key in ("exe", "prefix", "working_dir", "main_file") and val.strip():
            out.setdefault(key, val.strip().strip("'\""))
    return out


def _lutris_resolve_exe(fields: dict, directory: str) -> str:
    """Absolute exe path for a Lutris entry, or "" when it can't be found on
    disk. exe may be absolute, ~-relative, or relative to the game folder."""
    exe = (fields.get("exe") or fields.get("main_file") or "").strip()
    if exe:
        p = Path(os.path.expanduser(exe))
        if not p.is_absolute():
            base = fields.get("working_dir") or directory
            p = Path(os.path.expanduser(base)) / exe if base else p
        if p.is_file():
            return str(p)
    # No usable exe recorded — a GOG install folder still names its own
    # launch target (goggame info / start.sh / Launch .lnk).
    if directory:
        return _gog_resolve_exe(directory)
    return ""


def find_gog_games_lutris() -> list[dict]:
    """
    Scan Lutris for installed Wine games (and native GOG games).

    Source of truth is pga.db (games table) under the Lutris data root,
    native and Flatpak. Current Lutris dropped pga.db's `exe` column — the
    exe lives in the game's .yml (`game: exe:`), named by `configpath` — so
    the exe is read from there; reading only the DB used to save the game
    FOLDER as the executable. Very old installs with no DB fall back to
    globbing the .yml files.

    Only runners NAGO can actually run are listed: `wine` (through Proton)
    and `linux` when the entry looks like a GOG install (native build —
    saved as a Native entry). DOSBox, ScummVM and Wine-Steam entries used to
    be imported as Proton games and could never start.
    """
    results: list[dict] = []
    seen: set[str] = set()

    for lutris_root in _lutris_library_paths():
        if not lutris_root.exists():
            continue
        yml_dirs = _lutris_yml_dirs(lutris_root)

        pga_db = lutris_root / "pga.db"
        if pga_db.exists():
            try:
                con = sqlite3.connect(f"file:{pga_db}?mode=ro", uri=True)
                con.row_factory = sqlite3.Row
                col_names = {row[1] for row in con.execute("PRAGMA table_info(games)").fetchall()}
                exe_col = "exe" if "exe" in col_names else "NULL as exe"
                service = "service" if "service" in col_names else "NULL AS service"
                product_id = "service_id" if "service_id" in col_names else "NULL AS service_id"
                inst_filter = "AND installed = 1" if "installed" in col_names else ""
                rows = con.execute(f"""
                    SELECT name, slug, runner, directory, {exe_col}, configpath, {service}, {product_id}
                    FROM games
                    WHERE (runner = 'wine'
                           OR (runner = 'linux'
                               AND (configpath LIKE '%gog%' OR directory LIKE '%gog%')))
                      {inst_filter}
                    ORDER BY name COLLATE NOCASE
                """).fetchall()
                con.close()
                for row in rows:
                    name = row["name"] or ""
                    slug = row["slug"] or ""
                    key  = slug or name
                    if not name or key in seen:
                        continue
                    directory = row["directory"] or ""
                    fields: dict = {}
                    if row["exe"]:
                        fields["exe"] = row["exe"]
                    cfg = (row["configpath"] or "").strip()
                    if cfg and "exe" not in fields:
                        for _d in yml_dirs:
                            _y = _d / f"{cfg}.yml"
                            if _y.is_file():
                                fields = _lutris_yml_fields(_y)
                                break
                    seen.add(key)
                    gog = str(row["service"] or "").lower() == "gog"
                    gid = str(row["service_id"] or "")
                    results.append({
                        "game_type":   "gog" if gog else "",
                        "gog_id":      gid if gog and gid.isdecimal() else "",
                        "name":        name,
                        "exe_path":    _lutris_resolve_exe(fields, directory),
                        "install_dir": directory,
                        "platform":    "linux" if row["runner"] == "linux" else "windows",
                        "source":      "Lutris",
                        "app_name":    slug,
                    })
            except Exception as e:
                _NAGOLog.session(f"[warn] find_gog_games_lutris: failed to query pga.db at {pga_db}: {e}")
            continue  # Don't also glob YAMLs if DB worked

        # Fallback: no DB at all (very old Lutris) — read the .yml files.
        for games_dir in yml_dirs:
            if not games_dir.is_dir():
                continue
            for yml_path in sorted(games_dir.glob("*.yml")):
                key = yml_path.stem
                if key in seen:
                    continue
                fields = _lutris_yml_fields(yml_path)
                name = fields.get("name", "")
                if not name:
                    continue
                directory = fields.get("working_dir") or fields.get("prefix") or ""
                seen.add(key)
                results.append({
                    "name":        name,
                    "exe_path":    _lutris_resolve_exe(fields, directory),
                    "install_dir": directory,
                    "source":      "Lutris",
                    "app_name":    key,
                })

    results.sort(key=lambda g: g["name"].lower())
    return results


def find_gog_games_minigalaxy() -> list[dict]:
    """Scan Minigalaxy's GOG installs.

    Minigalaxy installs each game under <install_dir>/<Title>/ (default
    ~/GOG Games) and records only the install dir + platform — never the exe.
    So we resolve the exe the same way Minigalaxy does at launch, via
    _gog_resolve_exe (goggame info → start.sh → Launch .lnk → real .exe).

    NAGO owns the prefix: wine_prefix is always empty here, so NAGO's own
    per-game prefix is used rather than Minigalaxy's <Title>/prefix folder.
    """
    results: list[dict] = []
    seen: set[str] = set()

    for root in _minigalaxy_install_dirs():
        if not root.is_dir():
            continue
        try:
            game_dirs = sorted(p for p in root.iterdir() if p.is_dir())
        except Exception as e:
            _NAGOLog.session(f"[warn] find_gog_games_minigalaxy: {root}: {e}")
            continue

        for game_dir in game_dirs:
            # Native GOG installs nest the payload under data/noarch; check it
            # first so start.sh / goggame info resolve against the real root.
            cand_dirs = [game_dir]
            noarch = game_dir / "data" / "noarch"
            if noarch.is_dir():
                cand_dirs.insert(0, noarch)

            gid = ""
            exe_abs = ""
            chosen_root = ""
            for cd in cand_dirs:
                gid = scan_install_dir_for_store(str(cd / "start.sh"), local_only=True)["store_id"]
                exe_abs = _gog_resolve_exe(str(cd), gid)
                if exe_abs:
                    chosen_root = str(cd)
                    break
            if not exe_abs:
                continue

            name = game_dir.name
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "name":        name,
                "exe_path":    exe_abs,
                "install_dir": chosen_root or str(game_dir),
                "source":      "Minigalaxy",
                "app_name":    gid or name,
                "gog_id":      gid if gid.isdecimal() else "",
            })

    results.sort(key=lambda g: g["name"].lower())
    return results


def find_all_gog_games() -> list[dict]:
    """Merge Heroic + Lutris + Minigalaxy results, deduplicating by name
    (case-insensitive)."""
    seen_names: set[str] = set()
    combined: list[dict] = []
    for game in (find_gog_games_heroic()
                 + find_gog_games_lutris()
                 + find_gog_games_minigalaxy()):
        key = game["name"].lower()
        if key not in seen_names:
            seen_names.add(key)
            combined.append(game)
    combined.sort(key=lambda g: g["name"].lower())
    return combined
