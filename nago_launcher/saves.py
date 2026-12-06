"""Save-backup helpers: Steam library roots, Ren'Py save detection and ludusavi root discovery."""

import os
import re
from pathlib import Path

from .common import XDG_DATA
from .prefix import derive_prefix_path


#
# Architecture
# ============
# Every backup/restore goes through two sequential phases:
#
#   Phase 1 — FIND (LudusaviFindWorker)
#     Resolves the game to a canonical Ludusavi manifest title. Resolution order
#     exactly mirrors ludusavi's own precedence:
#       Steam ID  →  GOG ID  →  Lutris ID  →  exact name  →  normalized/fuzzy
#     Shortcut: if `ludusavi_title` is cached in the DB, find + verify are
#     skipped entirely (stored-title shortcut). The shortcut self-heals: a
#     preview runs first to confirm the title still resolves saves; if it
#     doesn't, the cache is cleared and the full resolution runs again.
#     For RenPy games not in the manifest, the NAGO game title is used directly
#     as the customGames key — no manifest resolution needed.
#
#   Phase 2 — BACKUP or RESTORE (LudusaviBackupWorker / LudusaviRestoreWorker)
#     Writes a per-game config.yaml (roots appropriate to the game type), then
#     runs `backup --api --force <title>` or `restore --api --force <title>`.
#     The title comes from Phase 1 or from the DB shortcut.
#
# Root strategy by game type
# ==========================
#   steam   → store=steam pointing at each library that holds the appid
#              + the main Steam install (for userdata/cloud saves).  Deduped.
#              Ludusavi handles Proton compatdata + registry itself.
#
#   proton  → store=otherWine  pointing at <prefix>  (or <prefix>/pfx if that
#              sub-dir exists — Proton-managed prefix layout).
#             + store=uplay    pointing at Ubisoft Game Launcher dir inside
#              drive_c, when present (resolves <ubisoftconnect> placeholder).
#             + store=other    pointing at the library parent (install_dir.parent)
#              so that <base> saves outside the prefix are found.
#
#   gog     → store=otherWine  pointing at <prefix> / <prefix>/pfx (same as above).
#             + store=other    pointing at the library parent (install_dir.parent)
#              covers <base> saves for all GOG games regardless of GOG ID.
#              Note: store=gog is NOT used — it requires GOG Galaxy running and
#              makes false store assumptions; store=other is more reliable.
#
#   native  → no root needed for manifest games (ludusavi scans ~/ / XDG dirs).
#              For RenPy games, a customGames entry is written to config.yaml
#              with glob paths pointing at ~/.renpy/<SaveDir>/ so saves are
#              backed up even when the game is not in the community manifest.
#
# The DB column `ludusavi_title` caches the resolved manifest title. It is the
# backbone of the stored-title shortcut in LudusaviFindWorker: when set, find +
# verify are skipped (after one self-heal preview confirms it still resolves
# saves). Written by the manual picker (trilogy disambiguation) and auto-cached
# after a clean single-title backup. Self-healing: cleared automatically if it
# ever stops resolving saves.
#
def _ludusavi_steam_root() -> str:
    """Return the main Steam install dir (contains steamapps + userdata), or ''.

    These are the canonical Linux locations of the Steam *client* install — the
    native package (~/.steam/steam), the XDG data dir (~/.local/share/Steam),
    Flatpak, and Snap. This is the one irreducible discovery floor: libraryfolders.vdf
    lives under the client install, and there's no API on Linux that reports where
    the client is, so we probe the known homes. Everything past this is data-driven.
    """
    candidates = [
        Path.home() / ".steam" / "steam",
        XDG_DATA / "Steam",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
        Path.home() / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
        Path.home() / "snap" / "steam" / "common" / ".steam" / "steam",
    ]
    for c in candidates:
        if (c / "steamapps").exists():
            return str(c)
    return ""


def _parse_steam_libraryfolders(steam_root: str) -> list:
    """Parse <steam_root>/steamapps/libraryfolders.vdf into a list of
    (library_path, set_of_appids).

    Hand-written VDF reader — no dependency. Handles the modern numbered-block
    format (each library is an object with "path" and an "apps" sub-block) and the
    legacy flat format (each numbered key maps directly to a path string, no apps).
    For the legacy format the appid set is empty, which is fine: callers fall back
    to checking each library on disk when no appid mapping is available.

    The format is a brace-delimited key/value tree, e.g.:
        "libraryfolders"
        {
            "0" { "path" "/home/u/.local/share/Steam"  "apps" { "8930" "123" } }
            "1" { "path" "/mnt/Games/SteamLibrary"      "apps" { "570"  "456" } }
        }
    """
    if not steam_root:
        return []
    vdf = Path(steam_root) / "steamapps" / "libraryfolders.vdf"
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []

    # Tokenize into quoted strings and braces. VDF strings are double-quoted; braces
    # are bare. This is enough for libraryfolders.vdf, which has no escaped quotes in
    # practice on Linux paths.
    tokens = re.findall(r'"((?:[^"\\]|\\.)*)"|(\{)|(\})', text)
    # Each match is a 3-tuple: (string, '{', '}') with two empty. Flatten to a stream.
    stream = []
    for s, ob, cb in tokens:
        if ob:
            stream.append(("{", None))
        elif cb:
            stream.append(("}", None))
        else:
            stream.append(("str", s.replace('\\\\', '\\')))

    libs = []  # list of (path, set(appids))

    # Walk the stream. We only care about library blocks: a "str" key (numeric)
    # followed by "{", inside which we find a "path" str and optionally an "apps"
    # block whose contents are appid/size string pairs.
    i = 0
    n = len(stream)

    def _read_block(idx):
        """Given idx pointing just after a '{', return (path, appids, next_idx)."""
        path = ""
        appids = set()
        depth = 1
        j = idx
        while j < n and depth > 0:
            tok, val = stream[j]
            if tok == "{":
                depth += 1
                j += 1
                continue
            if tok == "}":
                depth -= 1
                j += 1
                continue
            # tok == "str"
            if depth == 1 and val == "path" and j + 1 < n and stream[j + 1][0] == "str":
                path = stream[j + 1][1]
                j += 2
                continue
            if depth == 1 and val == "apps" and j + 1 < n and stream[j + 1][0] == "{":
                # Read appid keys inside the apps sub-block.
                k = j + 2
                adepth = 1
                expect_key = True  # within apps, tokens alternate key, value, key...
                while k < n and adepth > 0:
                    atok, aval = stream[k]
                    if atok == "{":
                        adepth += 1
                    elif atok == "}":
                        adepth -= 1
                    elif atok == "str" and adepth == 1:
                        # Pairs are "appid" "size". Only the key (every other token,
                        # starting with the first) is an appid; skip the size value.
                        if expect_key:
                            appids.add(aval)
                        expect_key = not expect_key
                    k += 1
                j = k
                continue
            j += 1
        return path, appids, j

    # Find the top-level "libraryfolders" block, then iterate its numbered children.
    while i < n:
        tok, val = stream[i]
        if tok == "str" and val == "libraryfolders" and i + 1 < n and stream[i + 1][0] == "{":
            i += 2
            depth = 1
            while i < n and depth > 0:
                tok, val = stream[i]
                if tok == "}":
                    depth -= 1
                    i += 1
                    continue
                if tok == "{":
                    depth += 1
                    i += 1
                    continue
                # Numbered library key at depth 1.
                if depth == 1 and tok == "str":
                    if i + 1 < n and stream[i + 1][0] == "{":
                        path, appids, nxt = _read_block(i + 2)
                        if path:
                            libs.append((path, appids))
                        i = nxt
                        continue
                    elif i + 1 < n and stream[i + 1][0] == "str":
                        # Legacy flat format: "0" "/path/to/library"
                        libs.append((stream[i + 1][1], set()))
                        i += 2
                        continue
                i += 1
            break
        i += 1

    return libs


def _ludusavi_steam_roots_for_appid(appid: str) -> list:
    """Return a list of {store: steam, path: ...} roots for a Steam game.

    Resolves the game's *actual* library (which may live on any drive / custom
    location) by reading libraryfolders.vdf and matching the appid, then emits:
      1. that library's root (holds steamapps/compatdata/<appid> — Proton prefix), and
      2. the main Steam install root (holds userdata — Steam Cloud / local saves),
    deduped. Both are needed because compatdata follows the game to its library
    while userdata stays in the main install.

    Falls back gracefully: if the main root can't be found, returns []. If the appid
    can't be matched in any library (uninstalled, or legacy vdf with no apps map),
    returns just the main root so behaviour is no worse than before.
    """
    main = _ludusavi_steam_root()
    if not main:
        return []

    appid = (appid or "").strip()
    libs = _parse_steam_libraryfolders(main)

    paths = []  # ordered, de-duplicated
    def _add(p):
        rp = str(Path(p))
        if rp and rp not in paths:
            paths.append(rp)

    # 1. The library that actually contains this appid.
    if appid:
        for lib_path, appids in libs:
            if appid in appids:
                _add(lib_path)
                break
        else:
            # No appid match via the apps map (legacy vdf, or appids absent). Probe
            # each library on disk for the compatdata/appmanifest as a fallback.
            if appid:
                for lib_path, _ in libs:
                    lp = Path(lib_path)
                    if (lp / "steamapps" / f"appmanifest_{appid}.acf").exists() or \
                       (lp / "steamapps" / "compatdata" / appid).exists():
                        _add(lib_path)
                        break

    # 2. The main install (userdata lives here regardless of where the game installs).
    _add(main)

    return [{"store": "steam", "path": p} for p in paths]


def resolve_steam_prefix(appid: str) -> "Path | None":
    """The actual WINEPREFIX folder Steam uses for `appid`
    (<library>/steamapps/compatdata/<appid>/pfx), or None if the appid can't
    be matched to a library or the compatdata folder doesn't exist yet
    (game never launched through Steam). Note this is Steam's own Proton
    runtime's prefix, not one umu/GE-Proton created — pointing a NAGO Tool
    at it works the same mechanically (it's just a WINEPREFIX path) but the
    prefix layout depends on whichever Proton version Steam last used."""
    appid = (appid or "").strip()
    if not appid:
        return None
    main = _ludusavi_steam_root()
    if not main:
        return None
    libs = _parse_steam_libraryfolders(main)
    candidates = [lib for lib, appids in libs if appid in appids]
    candidates += [lib for lib, _ in libs if lib not in candidates]
    for lib_path in candidates:
        pfx = Path(lib_path) / "steamapps" / "compatdata" / appid / "pfx"
        if pfx.exists():
            return pfx
    return None


def _find_ubisoft_launcher(drive_c: Path) -> str:
    """
    Return the in-prefix 'Ubisoft Game Launcher' dir if Ubisoft Connect is installed
    inside this prefix, else ''. Games like AC Odyssey run through Connect, which
    stores saves under <launcher>/savegames/<userid>/<gameid>/. Ludusavi can only
    resolve the manifest's <ubisoftconnect> placeholder when it's given a uplay root
    pointed here — a bare otherWine root leaves that placeholder unresolved.
    """
    for prog in ("Program Files (x86)", "Program Files"):
        cand = drive_c / prog / "Ubisoft" / "Ubisoft Game Launcher"
        try:
            if cand.is_dir():
                return str(cand)
        except Exception:
            continue
    # Fallback: Connect installed to a custom location. Walk drive_c to a bounded
    # depth and return the first 'Ubisoft Game Launcher' dir found. Depth-capped at
    # 4 so we never crawl an entire prefix (deep game trees would be slow). Only
    # reached when the two standard paths miss, and only for proton games — so this
    # rarely fires and costs nothing in the common case.
    try:
        base_depth = len(drive_c.parts)
        for cur_root, dirs, _files in os.walk(drive_c):
            if (len(Path(cur_root).parts) - base_depth) >= 4:
                dirs[:] = []  # stop descending past depth 4
                continue
            if "Ubisoft Game Launcher" in dirs:
                return str(Path(cur_root) / "Ubisoft Game Launcher")
    except Exception:
        pass
    return ""


def _find_renpy_save_dir_candidates(game: dict) -> list[str]:
    """
    Scan ~/.renpy/ for folders that match this RenPy game's save directory.

    Match logic: split each folder name on the last '-' to isolate the
    save_directory part (e.g. 'SecretsandPromises' from
    'SecretsandPromises-1750058512'). Compare that left part
    case-insensitively against:
      1. Stripped stem(s) of any .sh file(s) in the game directory  (priority)
      2. Stripped NAGO game title                                    (fallback)

    Returns a list of matching folder names (not full paths). Caller decides
    what to do with 0, 1, or multiple results.
    """
    renpy_root = Path.home() / ".renpy"
    if not renpy_root.exists():
        return []

    exe   = (game.get("exe_path") or "").strip()
    title = (game.get("name") or "").strip()

    # Build ordered list of stripped candidates: .sh name(s) first, title last.
    strip_cands: list[str] = []
    if exe:
        game_dir = Path(exe).parent
        try:
            for sh in game_dir.glob("*.sh"):
                s = re.sub(r"[^A-Za-z0-9]", "", sh.stem).lower()
                if s and s not in strip_cands:
                    strip_cands.append(s)
        except Exception:
            pass
    if title:
        s = re.sub(r"[^A-Za-z0-9]", "", title).lower()
        if s and s not in strip_cands:
            strip_cands.append(s)

    if not strip_cands:
        return []

    matches: list[str] = []
    try:
        for folder in renpy_root.iterdir():
            if not folder.is_dir():
                continue
            fname = folder.name
            if "-" not in fname:
                continue
            left = fname.rsplit("-", 1)[0].lower()
            if any(left == c for c in strip_cands):
                if fname not in matches:
                    matches.append(fname)
    except Exception:
        pass
    return matches


def _detect_renpy(exe_path: str) -> bool:
    """Return True if the game appears to be a RenPy game.
    Detection: presence of a 'renpy/' subfolder at or near the game root."""
    if not exe_path:
        return False
    try:
        game_dir = Path(exe_path).parent
        for _ in range(3):
            if (game_dir / "renpy").is_dir():
                return True
            parent = game_dir.parent
            if parent == game_dir:
                break
            game_dir = parent
    except Exception:
        pass
    return False


def _renpy_save_globs(game: dict) -> list[str]:
    """
    Return ludusavi file glob paths covering all RenPy save locations.

    Each save directory gets two globs: one for root-level files (/*) and
    one for subdirectories (/**). Ludusavi's ** does not match files directly
    in the target directory, so both are required for a complete backup.

    Native game type (~/.renpy/ is the canonical location; game/saves/ is a
    read-only mirror managed by RenPy and does not need separate backup):
      - ~/.renpy/<SaveDir>/*    (root-level save files)
      - ~/.renpy/<SaveDir>/**   (subdirectory saves, e.g. sync/)

    <SaveDir> is resolved in priority order:
      1. stored renpy_save_dir from DB (exact, set after first scan/backup)
      2. scan result from _find_renpy_save_dir_candidates (exact if 1 match)
      3. glob fallback <StrippedTitle>* if no match yet

    Wine game type (proton / gog):
      - <prefix>/drive_c/users/*/AppData/Roaming/RenPy/<StrippedTitle>*/*
      - <prefix>/drive_c/users/*/AppData/Roaming/RenPy/<StrippedTitle>*/**
    """
    gt    = (game.get("game_type") or "").strip()
    exe   = (game.get("exe_path") or "").strip()
    title = (game.get("name") or "").strip()
    if not exe or not title:
        return []

    # Strip to alphanumeric — RenPy save dirs drop spaces/punctuation.
    stripped = re.sub(r"[^A-Za-z0-9]", "", title)
    if not stripped:
        return []

    home_str = str(Path.home())
    globs: list[str] = []

    if gt == "native":
        stored_dir = (game.get("renpy_save_dir") or "").strip()
        if stored_dir:
            # Exact path known — use it directly.
            globs.append(f"{home_str}/.renpy/{stored_dir}/*")
            globs.append(f"{home_str}/.renpy/{stored_dir}/**")
        else:
            candidates = _find_renpy_save_dir_candidates(game)
            if len(candidates) == 1:
                globs.append(f"{home_str}/.renpy/{candidates[0]}/*")
                globs.append(f"{home_str}/.renpy/{candidates[0]}/**")
            else:
                # 0 = not launched yet; >1 = ambiguous — use glob fallback.
                globs.append(f"{home_str}/.renpy/{stripped}*/*")
                globs.append(f"{home_str}/.renpy/{stripped}*/**")

    elif gt in ("proton", "gog"):
        override = (game.get("prefix_path") or "").strip()
        if override and Path(override).exists():
            base = Path(override)
        else:
            gid = game.get("id")
            if not gid:
                return []
            base = derive_prefix_path(game.get('name', ''), gid)
        pfx = base / "pfx"
        target = pfx if (pfx / "drive_c").exists() else base
        drive_c = target / "drive_c"
        globs.append(f"{drive_c}/users/*/AppData/Roaming/RenPy/{stripped}*/*")
        globs.append(f"{drive_c}/users/*/AppData/Roaming/RenPy/{stripped}*/**")

    return globs


def _ludusavi_library_root(game: dict) -> list[dict]:
    """Return the store=other library root for this game, or [] if it can't be
    resolved.

    store=other on the install dir's PARENT covers install-folder saves — games
    that write next to themselves rather than into $HOME. Unlike store=gog it
    fires no store-specific manifest conditions, so it is safe for every game
    type without asserting anything about where the game came from.

    Shared by the proton/gog and native branches of ludusavi_roots_for_game
    deliberately: this block used to live only inside the proton/gog branch, so
    a native game got NO roots at all and any game saving into its own folder
    was silently unbackupable. That stayed invisible while native meant "not a
    store game", and surfaced the moment GOG Linux builds could be typed native
    (see the WINDOWS_EXE_EXTS gate). Measured case: Nox via OpenNox — ludusavi
    resolved the right title from --gog-id and then discarded it, because with
    roots=0 there was nowhere the manifest's paths could match.

    Native games whose saves live under $HOME do not need this — ludusavi's
    default home scanning already finds them — and RenPy games bypass roots
    entirely via the custom-games globs in _renpy_save_globs. This covers the
    third case: native, install-folder saves, no bespoke handler.

    Prefer install_dir from DB (user-confirmed ground truth); fall back to the
    _find_install_dir heuristic only when the DB value is absent.
    """
    db_install_dir = (game.get("install_dir") or "").strip()
    exe = (game.get("exe_path") or "").strip()
    try:
        if db_install_dir and Path(db_install_dir).is_dir():
            install_dir = db_install_dir
        elif exe:
            install_dir = _find_install_dir(exe)
        else:
            return []
        if not install_dir:
            return []
        library = str(Path(install_dir).parent)
        if not library:
            return []
        return [{"store": "other", "path": library}]
    except Exception:
        return []


def ludusavi_roots_for_game(game: dict) -> list[dict]:
    """
    Per game-type, return the Ludusavi root(s) to scan.

      • proton / gog : store=otherWine  on the Wine prefix (folder containing
                       drive_c). Covers in-prefix saves.
                       store=other      on the library parent (exe_path.parent).
                       Covers install-folder saves. store=other fires no store-
                       specific manifest conditions, so it works regardless of
                       whether the game is GOG, Steam-manifest, or unlabelled.
                       The sibling false-positive problem (e.g. trilogy games)
                       is handled by the ambiguous picker: when multiple titles
                       pass verification, the user picks once and the confirmed
                       title is stored in DB, bypassing find on all subsequent
                       backups.
                       store=uplay      added for proton games when Ubisoft
                       Connect is found in drive_c.
      • steam        : store=steam roots — ludusavi handles Proton natively.
      • native       : store=other on the library parent, same as above —
                       covers games that save into their own install folder.
                       Saves under $HOME need no root (ludusavi scans home by
                       default) and RenPy uses custom-games globs instead.
    """
    gt = (game.get("game_type") or "").strip()
    if gt in ("proton", "gog"):
        # ── Wine prefix root ───────────────────────────────────────────────
        # Build the prefix path without creating the directory, which would
        # leave empty prefix folders for games that have never been launched.
        override = (game.get("prefix_path") or "").strip()
        if override and Path(override).exists():
            base = Path(override)
        else:
            gid = game.get("id")
            if not gid:
                return []
            base = derive_prefix_path(game.get('name', ''), gid)
        pfx = base / "pfx"
        target = pfx if (pfx / "drive_c").exists() else base
        roots = [{"store": "otherWine", "path": str(target)}]

        # ── Ubisoft Connect (proton only) ──────────────────────────────────
        if gt == "proton":
            ubi = _find_ubisoft_launcher(Path(target) / "drive_c")
            if ubi:
                roots.append({"store": "uplay", "path": ubi})

        # ── Library root (store=other) ─────────────────────────────────────
        for _r in _ludusavi_library_root(game):
            if _r["path"] not in {r["path"] for r in roots}:
                roots.append(_r)

        return roots

    if gt == "steam":
        appid = (game.get("exe_path") or "").strip()
        return _ludusavi_steam_roots_for_appid(appid)

    # native — no Wine prefix, but install-folder saves still need a library
    # root. Saves under $HOME are found by ludusavi's default home scanning
    # without any root, and RenPy games use custom-games globs instead; this
    # covers the remaining case (game writes next to itself). Returns [] when
    # the install dir can't be resolved, which is the old behaviour.
    return _ludusavi_library_root(game)


def _find_install_dir(exe_path: str) -> str:
    """
    Return the game's install directory as a string, or '' on failure.

    Walks up from the exe looking for a GOG (goggame-*.info) or Epic
    (.egstore/*.mancpn) breadcrumb file — both stores always place theirs at
    the true install root, regardless of how deep the exe itself is nested
    (e.g. <install>/bin/x64/release/game.exe). Checked unconditionally, not
    gated on the game's stored type — the breadcrumb file is the ground
    truth; a stored type tag is just a cached guess at it, and can be
    "proton" for a GOG/Epic install found via raw Browse rather than
    imported through a dedicated flow (see _scan_exe_for_store).

    Falls back to exe_path.parent (the exe's immediate folder) when no
    breadcrumb is found, which is the install root for the vast majority of
    layouts anyway.
    """
    if not exe_path:
        return ""
    current = Path(exe_path).parent
    # Walk up to 6 levels looking for either breadcrumb.
    for _ in range(6):
        if not current.is_dir():
            break
        if any(current.glob("goggame-*.info")):
            return str(current)
        egstore = current / ".egstore"
        if egstore.is_dir() and any(egstore.glob("*.mancpn")):
            return str(current)
        if current.parent == current:
            break
        current = current.parent

    # Fallback: use _game_scan_root structural strip (strips known binary
    # subdirs like bin/win64/windows/x64) for a more accurate install root.
    # Falls back to exe.parent if _game_scan_root returns None.
    _scan = _game_scan_root(exe_path)
    return str(_scan) if _scan is not None else str(Path(exe_path).parent)


def _game_scan_root(exe_path: str) -> "Path | None":
    """
    Resolve the game's true install root from an exe path, config-free.

    Two-pass approach:

    Pass 1 — breadcrumb search (walks upward unconditionally, up to 6 levels).
      Looks for a GOG (goggame-*.info) or Epic (.egstore/*.mancpn) breadcrumb at
      each level.  These files live in the actual game root regardless of how the
      exe is nested, so this handles arbitrary subfolder names like
      Bin/Win64MasterMasterGogPGO/ that would not be in any static name set.
      Returns immediately when a breadcrumb is found.

    Pass 2 — structural strip (only if no breadcrumb was found).
      Walks up from exe parent stripping well-known binary-subdir names
      (Binaries/Win64/bin/x64/...) until a non-bin-subdir directory is reached.
      A flat layout (exe at root) stops on the first step.

    Bounded to 6 levels; never crosses a mount boundary or the filesystem root.
    """
    if not exe_path:
        return None

    start = Path(exe_path).parent
    if not start.is_dir():
        return start

    # Pass 1: walk upward looking for a store breadcrumb.
    cur = start
    for _ in range(6):
        if any(cur.glob("goggame-*.info")):
            return cur
        _eg = cur / ".egstore"
        if _eg.is_dir() and any(_eg.glob("*.mancpn")):
            return cur
        parent = cur.parent
        if parent == cur or os.path.ismount(str(cur)):
            break
        cur = parent

    # Pass 2: no breadcrumb -- strip known binary-subdir names.
    _BIN_SUBDIRS = {"binaries", "bin", "win64", "win32", "win", "windows",
                    "x64", "x86", "x86_64", "amd64", "release", "shipping",
                    "retail", "redist"}
    cur = start
    for _ in range(6):
        parent = cur.parent
        if parent == cur or os.path.ismount(str(cur)):
            return cur
        if cur.name.lower() in _BIN_SUBDIRS:
            cur = parent
            continue
        return cur
    return cur
