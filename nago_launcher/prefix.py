"""umu-run lookup, game names, Wine prefix paths and claims, environment building, MangoHud and DLL overrides."""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .common import OPTISCALER_HOME, PREFIXES_PATH, UMU_BIN, UMU_HOME
from .logs import _NAGOLog
from .db import db_con, load_config, save_config


def find_umu_run() -> str:
    """
    Locate the umu-run binary. NAGO always prefers its own bundled copy.
    Falls back to PATH only if the user has explicitly installed one elsewhere
    (and NAGO doesn't have its own yet).
    """
    if UMU_BIN.exists():
        return str(UMU_BIN)
    # PATH fallback for users who already have one installed
    hit = shutil.which("umu-run")
    if hit:
        return hit
    return ""

def umu_install_kind() -> str:
    """
    Returns:
      'managed' if NAGO's own bundled umu-run is installed
      'system'  if some other umu-run is on PATH
      ''        if neither is found
    """
    if UMU_BIN.exists():
        return "managed"
    if shutil.which("umu-run"):
        return "system"
    return ""


_umu_version_cache: str | None = None                   # None = not yet resolved


def _invalidate_umu_version_cache():
    global _umu_version_cache
    _umu_version_cache = None


def _since_launch_ms() -> int:
    """Milliseconds since this process was exec'd — includes Python's own
    start-up and every import, which a timer started inside the code can't
    see. From /proc/self/stat (start time in clock ticks since boot) against
    CLOCK_BOOTTIME; 10 ms resolution. -1 if unavailable."""
    try:
        with open("/proc/self/stat", "rb") as f:
            _st = f.read().rsplit(b")", 1)[1].split()
        _start = int(_st[19]) / os.sysconf("SC_CLK_TCK")   # field 22
        return int((time.clock_gettime(time.CLOCK_BOOTTIME) - _start) * 1000)
    except Exception:
        return -1


def get_umu_version() -> str:
    """
    Get a printable version/identifier for the active umu-launcher install.
    For NAGO-managed installs, reads the cached tag from config.json.
    Falls back to running `umu-run --version` for system installs.
    Also migrates any leftover version.txt file from earlier builds.
    Result is module-level cached — call _invalidate_umu_version_cache() after
    install/update to force a fresh read on the next call.
    """
    global _umu_version_cache
    if _umu_version_cache is not None:
        return _umu_version_cache

    if UMU_BIN.exists():
        cfg = load_config()
        tag = (cfg.get("umu_version") or "").strip()
        if tag:
            _umu_version_cache = tag
            return _umu_version_cache

        # Migrate from the old version.txt sidecar if it still exists
        version_file = UMU_HOME / "version.txt"
        if version_file.exists():
            try:
                tag = version_file.read_text().strip()
                if tag:
                    cfg["umu_version"] = tag
                    save_config(cfg)
                    version_file.unlink(missing_ok=True)
                    _umu_version_cache = tag
                    return _umu_version_cache
            except Exception as e:
                _NAGOLog.session(f"[warn] get_umu_version: failed to read version.txt: {e}")
        _umu_version_cache = "installed"
        return _umu_version_cache

    # System install: version resolved asynchronously via UmuVersionSubprocessWorker.
    # Return a placeholder here — _refresh_umu_status() will update the label
    # once the worker emits its result.
    binary = shutil.which("umu-run")
    if not binary:
        _umu_version_cache = ""
        return _umu_version_cache

    # Don't block — caller should use UmuVersionSubprocessWorker for system installs.
    # Return empty string as sentinel; worker will call _invalidate_umu_version_cache()
    # and emit the real version when done.
    return ""

def _set_pdeathsig_sigterm():
    """
    preexec_fn for subprocess.Popen — makes the child process receive SIGTERM
    automatically when this process (NAGO) dies unexpectedly.
    Linux-only. Safe no-op if prctl is unavailable.
    Only applied to NAGO-managed tools (upscaler), never to the game itself.
    """
    try:
        import ctypes
        import signal as _signal
        PR_SET_PDEATHSIG = 1
        ctypes.CDLL("libc.so.6").prctl(PR_SET_PDEATHSIG, _signal.SIGTERM)
    except Exception:
        pass


def slugify(name: str, fallback: str = "game", max_len: int = 100) -> str:
    """
    Turn an arbitrary game name into a filesystem-safe slug.
    'Kingdom Come: Deliverance II' → 'Kingdom_Come_Deliverance_II'
    Capped at max_len characters to keep filenames sane.
    """
    if not name:
        return fallback
    cleaned = "".join(c if c.isalnum() or c in " -_" else "" for c in name)
    cleaned = "_".join(cleaned.split())
    cleaned = cleaned.strip("_-")
    return (cleaned or fallback)[:max_len]


def clean_game_name(name: str) -> str:
    """A game name as one line: line breaks, tabs and runs of spaces collapse
    to single spaces. Names are titles — the dialog wraps them visually, so a
    stored line break only ever came from a paste and broke card labels."""
    return " ".join((name or "").split())


# Folder names that say where a game sits, not what it is. A folder-based
# name guess that lands on one of these falls through to the exe name.
_GENERIC_GAME_DIRS = frozenset({
    "game", "games", "bin", "bin32", "bin64", "binaries", "win", "win32",
    "win64", "windows", "x64", "x86", "x86_64", "amd64", "release", "shipping",
    "app", "application", "data", "files", "common", "noarch", "drive_c",
    "program files", "program files (x86)", "gog games", "steamapps",
    "downloads", "desktop", "home", "prefix", "pfx", "linux", "linux64",
    "system", "exe", "build", "dist", "portable", "install", "setup",
    "programs", "heroic", "lutris", "nwjs", "www",
})


def _tidy_folder_title(name: str) -> str:
    """Folder name → title: drops [tags]/{tags} and trailing version or build
    numbers ('Foo v1.2.3', 'Foo_Build_1234'), turns '_' (and '.' in a
    dotted name like 'Some.Game.Name') into spaces. Case is kept as written."""
    n = re.sub(r"[\[{][^\]}]*[\]}]", " ", name or "").strip()
    # Decided BEFORE the version strip: 'Some.Game.v1.2.3' is a dotted name
    # even though only one dot survives once the version is gone.
    _dotted = " " not in n and n.count(".") >= 2
    _ver = re.compile(r"[\s._\-]+(?:v|ver|version)\.?\s*\d+(?:[._]\d+)*[a-z]?\s*$",
                      re.IGNORECASE)
    _bld = re.compile(r"[\s._\-]+build[\s._\-]*\d+\s*$", re.IGNORECASE)
    for _ in range(3):
        n2 = _bld.sub("", _ver.sub("", n))
        if n2 == n:
            break
        n = n2
    if _dotted:
        n = n.replace(".", " ")
    n = n.replace("_", " ")
    return " ".join(n.split()).strip(" -")


def _tidy_exe_title(stem: str) -> str:
    """Exe stem → title, without str.title() (which made "Assassin'S"):
    strips Unreal's '-Win64-Shipping' and bitness tails, '_' → space, and
    capitalises only an all-lowercase stem ('witcher3' → 'Witcher3')."""
    s = re.sub(r"[-_ ]?(?:win(?:64|32)[-_ ]?)?shipping$", "", stem or "", flags=re.IGNORECASE)
    s = re.sub(r"[-_ ](?:win64|win32|x64|x86|64bit|32bit)$", "", s, flags=re.IGNORECASE)
    s = " ".join(s.replace("_", " ").split())
    if s and s == s.lower():
        s = s[0].upper() + s[1:]
    return s or (stem or "")


def name_from_path(exe_path: str, install_dir: str = "") -> str:
    """Best name guess for a game with no store breadcrumb: the install
    folder's name (usually the real title — 'Rance IX - The Helmanian
    Revolution' rather than 'Rance9'), tidied; the exe name when that folder
    is a generic one (bin, Win64, Game, your home folder...)."""
    if not exe_path:
        return ""
    try:
        folder = Path(install_dir).name if install_dir else Path(exe_path).parent.name
    except Exception:
        folder = ""
    title = _tidy_folder_title(folder)
    if (len(title) >= 2 and title.lower() not in _GENERIC_GAME_DIRS
            and folder != Path.home().name):
        return title
    return _tidy_exe_title(Path(exe_path).stem)


_HOST_LOCALES: "set[str] | None" = None


def host_locale_available(name: str) -> bool:
    """True when glibc on this machine has `name` (e.g. 'ja_JP.UTF-8').
    Matters for System Wine and native games, which use the host's locales
    directly — Proton runs inside umu's runtime, which generates missing
    locales itself. Unknown (no `locale` tool) counts as available."""
    global _HOST_LOCALES
    if _HOST_LOCALES is None:
        try:
            _r = subprocess.run(["locale", "-a"], capture_output=True,
                                text=True, timeout=3)
            _HOST_LOCALES = {l.strip().lower().replace("-", "")
                             for l in _r.stdout.splitlines() if l.strip()}
        except Exception:
            _HOST_LOCALES = set()
    if not _HOST_LOCALES:
        return True
    return name.lower().replace("-", "") in _HOST_LOCALES

def get_prefixes_root() -> Path:
    """Return the directory where game prefixes live. Honors `prefixes_path` in config."""
    cfg = load_config()
    custom = (cfg.get("prefixes_path") or "").strip()
    if custom:
        # Expand ~ and environment variables for portability
        return Path(os.path.expandvars(os.path.expanduser(custom)))
    return PREFIXES_PATH

# ── Prefix naming & id-anchored resolution ───────────────────────────────────
# Every game/tool prefix folder is named "<slug><SEP><id>" where SEP is '@'.
# '@' is filesystem-legal everywhere (incl. FAT/exFAT), needs no shell quoting,
# and slugify() strips it (only alnum, space, '-', '_' survive), so a title's
# slug can never contain the separator and thus never collide with the id
# segment. games.id (INTEGER PRIMARY KEY AUTOINCREMENT — unique, never
# reused) is the authoritative key; the slug is human-readable only and may go
# stale after a rename (nothing reads it — resolution uses the stored
# prefix_path, or for un-pinned legacy rows an id-exact folder match).
PREFIX_ID_SEP = "@"


def derive_prefix_path(name: str, game_id) -> Path:
    """Canonical prefix path for a game/tool: <root>/<slug><SEP><id>. Pure —
    never creates the directory."""
    return get_prefixes_root() / f"{slugify(name)}{PREFIX_ID_SEP}{game_id}"


def _current_prefix_base(game: dict) -> str:
    """The game's current prefix folder (base, without the umu 'pfx' symlink
    segment). Prefers an explicit prefix_path override, else derives it from the
    current id via derive_prefix_path. Used as the redirect target when a
    backup's baked paths point at an old prefix. '' when it can't be resolved."""
    override = (game.get("prefix_path") or "").strip()
    if override:
        base = Path(override)
    else:
        gid = game.get("id")
        if not gid:
            return ""
        base = derive_prefix_path(game.get("name", ""), gid)
    if base.name == "pfx":
        base = base.parent
    return str(base)


def _prefix_folder_id(folder_name: str):
    """The game id a prefix folder belongs to (as str), or None. Handles the
    current '<slug><SEP><id>' scheme and the legacy '<slug>_<id>' scheme so
    pre-separator folders still resolve without any migration."""
    if PREFIX_ID_SEP in folder_name:
        tail = folder_name.rsplit(PREFIX_ID_SEP, 1)[-1]
        return tail if tail.isdigit() else None
    m = re.search(r"_(\d+)$", folder_name)
    return m.group(1) if m else None


def _prefix_folder_slug(folder_name: str) -> str:
    """The human-readable slug portion of a prefix folder name, id stripped.
    Handles both the '<slug><SEP><id>' and legacy '<slug>_<id>' schemes."""
    if PREFIX_ID_SEP in folder_name:
        return folder_name.rsplit(PREFIX_ID_SEP, 1)[0]
    return re.sub(r"_\d+$", "", folder_name)


def find_prefix_by_id(game_id) -> "Path | None":
    """Return the on-disk prefix folder whose id segment equals game_id, or
    None. Id-exact (not slug-prefix), so 'gog_galaxy<SEP>5' can never match a
    sibling 'gog_galaxy_2<SEP>6'. Used only to self-heal un-pinned legacy rows.

    A current-scheme '<slug><SEP><id>' folder always wins over a legacy
    '<slug>_<id>' one, and ties are broken by name, so the answer no longer
    depends on directory listing order when an unrelated folder that merely
    ends in '_<id>' sits in the same root."""
    root = get_prefixes_root()
    if not root.exists():
        return None
    gid_str = str(game_id)
    exact, legacy = [], []
    try:
        for entry in root.iterdir():
            if entry.is_dir() and _prefix_folder_id(entry.name) == gid_str:
                (exact if PREFIX_ID_SEP in entry.name else legacy).append(entry)
    except Exception:
        return None
    for group in (exact, legacy):
        if group:
            return sorted(group, key=lambda e: e.name)[0]
    return None


def resolve_prefix(game: dict, *, persist: bool = True) -> Path:
    """
    Resolve a Proton/GOG game's WINEPREFIX path, id-anchored. Never creates the
    directory. Order:
      1. A stored prefix_path (custom override OR canonical pin) is honored
         as-is — even when the folder isn't bootstrapped yet (umu creates it on
         first launch). Never cleared: with the path pinned there is nothing to
         re-derive, so the old "missing -> wipe" drift is gone.
      2. Otherwise an existing on-disk folder matching this id (an un-pinned
         legacy row) — pinned when persist=True so later reads are direct.
      3. Otherwise the canonical derived path — pinned when persist=True.
    persist=False callers (context menu, delete) read without writing.
    """
    stored = (game.get("prefix_path") or "").strip()
    if stored:
        return Path(stored)
    gid  = game.get("id")
    name = game.get("name", "")
    found = find_prefix_by_id(gid) if gid else None
    pfx = found if found is not None else derive_prefix_path(name, gid)
    if persist and gid:
        try:
            _con = db_con()
            _con.execute("UPDATE games SET prefix_path=? WHERE id=?", (str(pfx), gid))
            _con.commit()
            _con.close()
            game["prefix_path"] = str(pfx)
        except Exception as e:
            _NAGOLog.session(f"[warn] resolve_prefix: failed to persist prefix_path for game {gid}: {e}")
    return pfx


def find_prefix_references(pfx_str: str, exclude_id: int) -> list:
    """Every OTHER row (game or tool) whose stored prefix_path names the same
    folder as pfx_str. Compared through _norm_prefix_path, so a trailing
    slash, a symlink or umu's '<prefix>/pfx' spelling still match (a browsed
    path can be stored in any of those forms; raw equality missed them).
    Used both to find who a prefix-sharing tool is really pointing at, and to
    find who ELSE is pointing at a prefix about to be deleted."""
    if not pfx_str:
        return []
    want = _norm_prefix_path(pfx_str)
    try:
        con = db_con()
        cur = con.execute(
            "SELECT * FROM games WHERE id!=? AND prefix_path IS NOT NULL "
            "AND prefix_path!=''", (exclude_id,))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        con.close()
        return [r for r in rows
                if _norm_prefix_path((r.get("prefix_path") or "").strip()) == want]
    except Exception as e:
        _NAGOLog.session(f"[warn] find_prefix_references failed for {pfx_str}: {e}")
        return []


def _norm_prefix_path(p) -> str:
    """Comparable form of a prefix path: ~ expanded, symlinks and '..' resolved,
    and a trailing umu 'pfx' segment dropped (umu makes <prefix>/pfx -> ., so
    both spellings name the same folder). Works on paths that don't exist."""
    try:
        s = os.path.realpath(os.path.expanduser(str(p)))
    except Exception:
        s = str(p)
    if os.path.basename(s) == "pfx":
        s = os.path.dirname(s)
    return s


def _path_within(path: str, root: str) -> bool:
    """True when path is root itself or lies inside it (string-prefix on a
    separator boundary, so 'Foo@1' never matches 'Foo@12')."""
    path = (path or "").strip()
    root = (root or "").rstrip("/")
    return bool(path and root) and (path == root or path.startswith(root + "/"))


def _live_prefix_claims(exclude_id) -> "tuple[set, set]":
    """Prefixes that belong to an entry that still exists, other than
    exclude_id: (ids, paths).

    ids   — every live row id as str, so a folder named '<slug>@<id>' (or the
            legacy '<slug>_<id>') for a live row is recognised even when that
            row's stored path points somewhere else.
    paths — every live row's stored prefix_path, or its canonical derived path
            when none is stored yet, normalised with _norm_prefix_path.

    Used by Add Game's prefix-reuse passes, which match old prefixes by name or
    exe and must never hand out — or delete — a prefix another entry is using.
    On a DB error it returns empty sets and logs; callers then fall back to the
    old behaviour rather than crashing an Add."""
    ids: set = set()
    paths: set = set()
    try:
        con = db_con()
        rows = con.execute(
            "SELECT id, name, prefix_path FROM games WHERE id != ?",
            (exclude_id,)).fetchall()
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[warn] _live_prefix_claims failed: {e}")
        return ids, paths
    for gid, name, pp in rows:
        ids.add(str(gid))
        pp = (pp or "").strip()
        paths.add(_norm_prefix_path(pp if pp else derive_prefix_path(name or "", gid)))
    return ids, paths


def _prefix_is_claimed(path, ids: set, paths: set) -> bool:
    """Whether a prefix folder belongs to a live entry (see _live_prefix_claims)."""
    p = Path(_norm_prefix_path(path))
    return _prefix_folder_id(p.name) in ids or str(p) in paths


def prefix_location_error(pfx) -> str:
    """'' when this prefix can be used or created where it is; otherwise the
    message to show. Creates nothing. A prefix that doesn't exist yet is fine
    as long as its parent folder does (umu builds it on first launch) or the
    parent is NAGO's own default prefixes folder. A missing parent anywhere
    else is an unmounted drive or a deleted custom folder — starting anyway
    would build a new, empty prefix on the wrong disk and the game would come
    up without its saves."""
    p = Path(pfx)
    if p.is_dir() or p.parent.is_dir():
        return ""
    if _norm_prefix_path(p.parent) == _norm_prefix_path(PREFIXES_PATH):
        return ""
    return (f"The prefix location isn't available:\n{p.parent}\n\n"
            f"If it's on another drive, make sure the drive is mounted. "
            f"NAGO won't create the folder itself — that could put the "
            f"prefix on the wrong disk.")


def prepare_prefix_for_run(game: dict, override: str = "") -> "tuple[str, str]":
    """The prefix a Run in Prefix / Winecfg / Winetricks call should use, ready
    to run in. Returns (prefix_path, error); a non-empty error means abort.

    Resolution is resolve_prefix() — the same as the game launch — so these
    tools can never target a different folder than the game runs in. They used
    to do "stored path if the folder exists, else get_game_prefix(id, name)",
    which silently built a second prefix whenever the pinned one hadn't been
    created yet: after a rename (Foo@5 pinned, Bar@5 created), for a legacy
    '<slug>_<id>' folder, or for a shared/custom prefix on a drive that wasn't
    mounted.

    override: an explicit path (the Edit/Add Tool prefix dropdown's current,
    possibly unsaved, choice) used instead of the row's stored one.

    Creates only the prefix folder itself, never its parents — except NAGO's
    own default prefixes folder. A missing parent anywhere else means a custom
    location that isn't there (unmounted drive, deleted folder), and creating
    it would put the prefix on the wrong disk."""
    pfx = Path(override) if override else resolve_prefix(game, persist=True)
    if pfx.is_dir():
        return str(pfx), ""
    parent = pfx.parent
    if not parent.is_dir():
        if _norm_prefix_path(parent) == _norm_prefix_path(PREFIXES_PATH):
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                return "", f"Couldn't create NAGO's prefixes folder:\n{parent}\n\n{e}"
        else:
            return "", (f"The prefix location isn't available:\n{parent}\n\n"
                        f"If it's on another drive, make sure the drive is mounted. "
                        f"NAGO won't create the folder itself — that could put the "
                        f"prefix on the wrong disk.")
    try:
        pfx.mkdir(exist_ok=True)
    except OSError as e:
        return "", f"Couldn't create the prefix folder:\n{pfx}\n\n{e}"
    return str(pfx), ""


# Environment variables NAGO computes itself and refuses to let either the
# global (Settings) or per-game env fields override. Each is derived from
# something the user already set through the UI — the prefix, the Proton
# selector, the install path — so letting a stray env var contradict it would
# desync NAGO's state from what the game actually runs in (wrong prefix for
# backups, wrong folder for prefix deletion).
NAGO_MANAGED_ENV = {
    "WINEPREFIX",
    "STEAM_COMPAT_DATA_PATH",
    "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "STEAM_COMPAT_INSTALL_PATH",
    "STEAM_COMPAT_LIBRARY_PATHS",
    "PROTONPATH",
    "GAMEID",
    "STORE",
}


def apply_user_env(env: dict, user_env: dict, allow_home: bool = False) -> list:
    """Merge user-supplied env vars into `env`, refusing NAGO_MANAGED_ENV keys.

    Returns the list of blocked key names (in encounter order, no duplicates)
    so callers can tell the user rather than dropping them silently.

    This exists because the guard used to be open-coded in the main launch
    path only. Four auxiliary runners — winetricks/winecfg under System Wine
    and under umu, the installer/browsed-exe run, and "Run File in Prefix" —
    applied the same user env with a bare `env[key] = value` and no filter, so
    a game's env field could point an installer at a different WINEPREFIX or
    PROTONPATH than the one NAGO tracks. That desyncs NAGO's idea of where the
    game lives from where it actually ran, which is precisely what
    NAGO_MANAGED_ENV exists to prevent (wrong prefix for backups, wrong folder
    for prefix deletion). One function, called everywhere, so the copies can't
    drift apart again.

    HOME is refused too unless `allow_home`: a HOME= redirect exists for
    NW.js games whose save plugin writes to os.homedir(), and for native
    games it is the user's business. Under umu/Proton it has no purpose —
    saves land in the Wine prefix — and real harm: umu keeps its runtimes in
    $HOME/.local/share, so a redirect left over from an NW.js experiment made
    umu download a complete second copy (~4 GB) into it. Only the NW.js and
    native launch paths pass allow_home=True; every Wine-based runner,
    including the auxiliary ones, keeps the real HOME.
    """
    blocked: list[str] = []
    for key, value in (user_env or {}).items():
        if key == "HOME" and not allow_home:
            if key not in blocked:
                blocked.append(key)
            continue
        if key in NAGO_MANAGED_ENV:
            if key not in blocked:
                blocked.append(key)
            continue
        env[key] = value
    return blocked


def mangohud_fps_cycle(exe_path: str = "", game_type: str = "",
                       configfile: str = "") -> tuple[list[int], str]:
    """The fps_limit list from the MangoHud config file MangoHud would load
    for this game, and that file's path. ([], "") when none sets one.

    Mirrors MangoHud's own lookup: MANGOHUD_CONFIGFILE if given, else
    MangoHud.conf next to the executable, else the per-app file in
    $XDG_CONFIG_HOME/MangoHud (wine-<exe>.conf for Wine runners, <exe>.conf
    for native), else the global MangoHud.conf. The first file that exists
    decides, as in MangoHud — a per-app file without fps_limit does not fall
    through to the global one. Read-only; never raises.
    """
    cfg_dir = Path(os.environ.get("XDG_CONFIG_HOME")
                   or (Path.home() / ".config")) / "MangoHud"
    candidates: list[Path] = []
    if configfile:
        candidates.append(Path(configfile).expanduser())
    else:
        if exe_path:
            exe = Path(exe_path)
            candidates.append(exe.parent / "MangoHud.conf")
            if game_type in ("proton", "gog"):
                candidates.append(cfg_dir / f"wine-{exe.stem}.conf")
            else:
                candidates.append(cfg_dir / f"{exe.name}.conf")
        candidates.append(cfg_dir / "MangoHud.conf")
    for path in candidates:
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        values: list[int] = []
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            key, sep, val = line.partition("=")
            if not sep or key.strip() != "fps_limit":
                continue
            # Later lines win, as in MangoHud's parser.
            values = []
            for part in val.replace("+", ",").split(","):
                try:
                    values.append(max(0, int(part.strip())))
                except ValueError:
                    pass
        return values, str(path)
    return [], ""


# Always in the Shift+F1 cycle once NAGO sets a cap, after the user's own
# fps_limit list (or after unlimited when there is no list).
MANGOHUD_FPS_CYCLE_EXTRA = (240,)


def nago_fps_cycle(cycle: list | None) -> list[int]:
    """The user's fps_limit list (else [0], unlimited) plus
    MANGOHUD_FPS_CYCLE_EXTRA, de-duplicated, in that order."""
    out = list(cycle or [0])
    for v in MANGOHUD_FPS_CYCLE_EXTRA:
        if v not in out:
            out.append(v)
    return out


def mangohud_uncapped_config(existing_config: str, cycle: list | None) -> str:
    """MANGOHUD_CONFIG for "No FPS cap" with MangoHud on.

    Without it NAGO left MANGOHUD_CONFIG alone, so MangoHud started at the
    first value of the fps_limit list in your MangoHud.conf — "No FPS cap"
    with a config list like 60,144,0 ran capped at 60. This starts the list
    at 0 (unlimited) and keeps the rest of it after, so Shift+F1 still cycles
    through your caps. Left untouched when there's nothing to undo — no list,
    or one that already starts at 0 — and when MANGOHUD_CONFIG you set
    yourself carries an fps_limit (yours wins, Rule 12). read_cfg goes first
    so your config file still loads (see merge_mangohud_fps_limit)."""
    terms = [t.strip() for t in (existing_config or "").split(",") if t.strip()]
    if any(t.lower().startswith("fps_limit=") for t in terms):
        return existing_config or ""
    if not cycle or int(cycle[0] or 0) == 0:
        return existing_config or ""
    values = [0]
    for v in list(cycle) + list(MANGOHUD_FPS_CYCLE_EXTRA):   # as a chosen cap gets
        if v not in values:
            values.append(v)
    terms = [t for t in terms if t.lower() != "read_cfg"]
    terms.append("fps_limit=" + "+".join(str(v) for v in values))
    return ",".join(["read_cfg"] + terms)


# MangoHud with its HUD hidden: an FPS cap set while the MangoHud switch is
# off still applies. MangoHud is started with no_display=1 — it skips drawing
# (compute_swapchain_display returns early) while its frame limiter, called
# from the present hook, runs regardless. Right Shift+F12 shows the HUD.
_MH_NO_DISPLAY_RE = re.compile(r"(?:^|,)\s*no_display\b", re.IGNORECASE)


def mangohud_add_no_display(cfg: str) -> str:
    """cfg with no_display=1 appended, unless it already says no_display
    (a value you typed yourself wins — Rule 12). read_cfg stays first."""
    if _MH_NO_DISPLAY_RE.search(cfg or ""):
        return cfg
    return f"{cfg},no_display=1" if cfg else "no_display=1"


# Store-launcher programs MangoHud's own built-in blacklist misses (checked
# against MangoHud's src/blacklist.cpp, Dec 2026: it already has EA app, Epic,
# GOG Galaxy, Battle.net, UplayWebCore and SocialClubHelper). Names are matched
# exactly, extension and case included, against the Windows exe name.
#
# Only the launchers actually installed in the game's prefix are listed:
# MangoHud copies each MANGOHUD_CONFIG value into a 256-byte buffer without a
# length check (overlay_params.cpp, parse_string), so the full list (~400
# characters) overflowed it — the tail was lost and spilled into the next
# setting ("Unknown option 'ing.exe+…'" in the game log).
# (label, folder under drive_c that marks it installed, exe names)
_MH_LAUNCHER_GROUPS = (
    ("Rockstar", "Program Files/Rockstar Games/Launcher",
     ("Launcher.exe", "LauncherPatcher.exe", "RockstarService.exe",
      "RockstarSteamHelper.exe")),
    ("Ubisoft", "Program Files (x86)/Ubisoft/Ubisoft Game Launcher",
     ("upc.exe", "UbisoftConnect.exe", "UbisoftGameLauncher.exe",
      "UbisoftGameLauncher64.exe", "UplayService.exe")),
    ("EA", "Program Files/Electronic Arts",
     ("EABackgroundService.exe", "EALocalHostSvc.exe", "Link2EA.exe")),
    ("Epic", "Program Files (x86)/Epic Games",
     ("EOSOverlayRenderer-Win64-Shipping.exe", "EOSOverlayRenderer-Win32-Shipping.exe")),
    ("GOG", "Program Files (x86)/GOG Galaxy",
     ("GalaxyClient Helper.exe", "GOG Galaxy Notifications Renderer.exe")),
)
# Web views several of those launchers draw their UI with: only listed when
# one of them is installed (a game could use one for its own menus).
_MH_WEBVIEWS = ("CefSharp.BrowserSubprocess.exe", "QtWebEngineProcess.exe")
MANGOHUD_LAUNCHER_BLACKLIST = tuple(n for g in _MH_LAUNCHER_GROUPS for n in g[2]) + _MH_WEBVIEWS
# Longest value MangoHud's 256-byte buffer holds (one byte for the end mark).
MANGOHUD_VALUE_MAX = 255


def _ci_exists(base: str, rel: str) -> bool:
    """base/rel exists, each part of rel matched ignoring case (an installer
    may spell 'Program Files (x86)/ubisoft' its own way). Every spelling is
    tried: on Linux 'Program Files' and 'program files' can both exist."""
    parts = rel.split("/")
    if not parts or parts == [""]:
        return os.path.isdir(base)
    low = parts[0].lower()
    try:
        hits = [e for e in os.listdir(base) if e.lower() == low]
    except OSError:
        return False
    rest = "/".join(parts[1:])
    return any(os.path.isdir(os.path.join(base, h))
               and (not rest or _ci_exists(os.path.join(base, h), rest))
               for h in hits)


def mangohud_launchers_in_prefix(pfx: str) -> list:
    """[(label, names)] for the store launchers installed in this prefix."""
    drive_c = os.path.join(pfx or "", "drive_c")
    if not pfx or not os.path.isdir(drive_c):
        return []
    found = [(label, names) for label, rel, names in _MH_LAUNCHER_GROUPS
             if _ci_exists(drive_c, rel)]
    if found:
        found.append(("web views", _MH_WEBVIEWS))
    return found


def mangohud_add_launcher_blacklist(cfg: str, game_exe: str = "", pfx: str = "") -> tuple:
    """(cfg, labels, dropped): cfg with the launchers installed in pfx added
    to its blacklist= term, so the HUD shows on the game and not on its
    store launcher. Your own blacklist names come first and are never
    dropped; NAGO's are added whole until the value would pass
    MANGOHUD_VALUE_MAX, the rest go to `dropped`. The game's own exe is
    never listed (a game really named Launcher.exe keeps its HUD). No
    launcher installed: cfg unchanged. Lists inside MANGOHUD_CONFIG are
    '+'-separated. A new MANGOHUD_CONFIG starts with read_cfg, or MangoHud
    would stop reading your config file (see merge_mangohud_fps_limit)."""
    groups = mangohud_launchers_in_prefix(pfx)
    if not groups:
        return cfg, [], []
    own = os.path.basename(game_exe or "")
    terms = [t.strip() for t in (cfg or "").split(",") if t.strip()]
    have = []
    for t in terms:
        if t.lower().startswith("blacklist="):
            have += [x.strip() for x in t.split("=", 1)[1].split("+") if x.strip()]
    names, dropped, labels = list(have), [], []
    for label, group in groups:
        took = False
        for n in group:
            if n in names or n == own:
                continue
            if len("+".join(names + [n])) > MANGOHUD_VALUE_MAX:
                dropped.append(n)
            else:
                names.append(n)
                took = True
        if took:
            labels.append(label)
    if names == have:
        return cfg, [], dropped
    terms = [t for t in terms if not t.lower().startswith("blacklist=")]
    if not terms:
        terms = ["read_cfg"]
    terms.append("blacklist=" + "+".join(names))
    return ",".join(terms), labels, dropped


def merge_mangohud_fps_limit(existing_config: str, fps_limit: int,
                             cycle: list | None = None) -> str:
    """Merge a chosen FPS limit into an existing MANGOHUD_CONFIG string.

    MANGOHUD_CONFIG is a comma-separated list of MangoHud config terms
    (colors, stats, position, etc.), not a single value — overwriting it
    wholesale to set fps_limit would destroy anything else a per-game env
    field already configured. This preserves every other term and only ever
    touches the fps_limit= entry: any existing one is dropped and replaced
    with NAGO's chosen value, so the launcher's dropdown is always
    authoritative for FPS specifically without clobbering the rest.

    Critically, this always puts read_cfg FIRST in the result. Per MangoHud's
    own docs, read_cfg only has an effect as the literal first parameter of
    MANGOHUD_CONFIG — its presence tells MangoHud to also load the user's
    real config file (position, colors, font size, which stats show, etc.)
    and layer MANGOHUD_CONFIG on top. Without it, setting MANGOHUD_CONFIG at
    all makes MangoHud use ONLY those parameters and silently discard the
    config file entirely, which is why picking an FPS limit was visibly
    changing MangoHud's whole look — it wasn't a config change, it was the
    user's config being dropped in favor of MangoHud's compiled-in defaults.
    Any read_cfg already present in existing_config is deduped and moved to
    the front rather than left wherever it was (or duplicated).

    The chosen limit goes FIRST in a list, followed by the rest of the
    user's own fps_limit cycle, so Shift+F1 (toggle_fps_limit) still works:
    MangoHud only cycles when fps_limit holds two or more values, and a
    lone fps_limit=N replaced the config file's whole list. The rest comes
    from an fps_limit already in existing_config (a per-game env value
    outranks the file, as in MangoHud), else from `cycle` (the config
    file's list, see mangohud_fps_cycle), else 0 so Shift+F1 at least
    toggles between the cap and unlimited. List values are joined with '+',
    MangoHud's separator for lists inside MANGOHUD_CONFIG.

    fps_limit=0 means "no override" (the "Unlimited" dropdown choice, not
    a request to cap at 0 FPS) and returns existing_config unchanged — NAGO
    isn't touching MANGOHUD_CONFIG at all in that case, so there's nothing
    to protect the user's config file from.
    """
    if not fps_limit:
        return existing_config or ""
    terms = [t.strip() for t in (existing_config or "").split(",") if t.strip()]
    env_cycle: list[int] = []
    for t in terms:
        if t.lower().startswith("fps_limit="):
            env_cycle = []
            for part in t.split("=", 1)[1].split("+"):
                try:
                    env_cycle.append(max(0, int(part.strip())))
                except ValueError:
                    pass
    terms = [t for t in terms if not t.lower().startswith("fps_limit=")]
    terms = [t for t in terms if t.lower() != "read_cfg"]
    rest = env_cycle or list(cycle or []) or [0]
    values = [int(fps_limit)]
    for v in rest:
        if v not in values:
            values.append(v)
    terms.append("fps_limit=" + "+".join(str(v) for v in values))
    return ",".join(["read_cfg"] + terms)


def parse_env_lines(raw: str) -> dict:
    """Parse newline-separated KEY=VALUE pairs into a dict.

    This is the canonical parser for the global-env config string written by
    the Settings page. It was previously open-coded in three places (the
    Settings grid build, Settings revert, and the launch path) which risked
    the copies drifting apart. Splits on the FIRST '=' only, so values may
    contain '=' (e.g. WINEDLLOVERRIDES=dinput8=n,b). Blank keys and lines
    without '=' are skipped. Never raises.
    """
    out: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        if not k or any(c.isspace() for c in k):
            continue
        v = v.strip()
        # One matching pair of surrounding quotes is shell habit, not part of
        # the value — the per-game field (shlex) already drops them.
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k] = v
    return out


# DLLs that mods drop beside a game's exe to load themselves — ReShade, ASI
# loaders, BepInEx, Special K, DirectDraw/D3D8 wrappers, Baldur's Gate 3's
# Script Extender (dwrite). Wine uses its own
# copy of these unless WINEDLLOVERRIDES says native first. Not d3d12: games
# ship Microsoft's Agility SDK as D3D12Core.dll, and overriding d3d12 would
# take vkd3d out.
_PROXY_DLLS = ("dxgi", "d3d8", "d3d9", "d3d10", "d3d11", "opengl32", "ddraw",
               "dinput8", "winmm", "version", "winhttp", "dsound", "dwrite",
               "xinput1_3", "xinput1_4", "xinput9_1_0")
# Shader compilers that graphics mods bring along — ReShade, ENB (its own
# d3dcompiler_46e), Community Shaders. Games ship d3dcompiler_47 too, and the
# two copies are the same Microsoft file, so it is only offered beside one of
# _PROXY_DLLS: a hook in the same folder means a mod setup.
_PROXY_COMPANIONS = ("d3dcompiler_47", "d3dcompiler_46e")
# The load orders Wine documents: native, builtin, either order, or empty
# (disabled).
_DLL_MODES = frozenset(("", "n", "b", "n,b", "b,n"))
_WDO_RE = re.compile(r"""(?<!\S)WINEDLLOVERRIDES=("[^"]*"|'[^']*'|\S*)""")


def parse_dll_overrides(value: str) -> tuple:
    """A WINEDLLOVERRIDES value → (DLL names it lists, problems). A problem
    is a group Wine would ignore or misread: no "=mode", or a mode outside
    n / b / n,b / b,n / empty. Groups are ";"-separated, names
    ","-separated, with or without ".dll"."""
    names, problems = set(), []
    for group in (value or "").split(";"):
        g = group.strip()
        if not g:
            continue
        if "=" not in g:
            problems.append(g)
            continue
        dlls, _, mode = g.partition("=")
        for d in dlls.split(","):
            d = d.strip().lower()
            if d.endswith(".dll"):
                d = d[:-4]
            if d:
                names.add(d)
        if mode.replace(" ", "").lower() not in _DLL_MODES:
            problems.append(g)
    return names, problems


def no_xalia(env: dict) -> None:
    """Keep Proton's Xalia (the gamepad helper for Windows dialogs, made for
    the Steam Deck) off NAGO's tool runs: Winecfg, Winetricks, Run in Prefix
    and installers. It crashed on winecfg's list boxes and printed a FATAL
    stack trace each time. Never set for games. A PROTON_USE_XALIA you set
    yourself wins (Rule 12). Call after your env vars are applied."""
    env.setdefault("PROTON_USE_XALIA", "0")


def no_wine_menu_entries(env: dict) -> None:
    """Stop Wine adding entries to your Linux app menu.

    Wine's winemenubuilder copies every Start-menu shortcut and file type a
    Windows program registers into ~/.local/share/applications (and mime,
    icons), pointing at NAGO's prefix. They clutter the menu, take over file
    types (.chm, .reg, ...) and go stale when the prefix is deleted.
    Disabled with an empty-mode override, added to the WINEDLLOVERRIDES
    already in env. A winemenubuilder entry you set yourself is left alone
    (Rule 12). Call after your env vars are applied."""
    wdo = (env.get("WINEDLLOVERRIDES") or "").strip()
    names, _ = parse_dll_overrides(wdo)
    if names & {"winemenubuilder", "winemenubuilder.exe"}:
        return
    env["WINEDLLOVERRIDES"] = ";".join(g for g in (wdo.strip(";"), "winemenubuilder.exe=") if g)


def add_dll_overrides(raw: str, dlls) -> str:
    """Add `dlls` as native-then-builtin to the WINEDLLOVERRIDES in an env
    field's text: into the value's first n,b group if it has one
    ("d3d11=n,b" → "d3d11,dwrite=n,b"), else as a new ";" group, else as a
    new variable at the end. The rest of the text is left exactly as typed."""
    raw = raw or ""
    names = ",".join(dlls)
    m = _WDO_RE.search(raw)
    if not m:
        return (raw.rstrip() + " " if raw.strip() else "") + f'WINEDLLOVERRIDES="{names}=n,b"'
    cur = m.group(1)
    if len(cur) >= 2 and cur[0] == cur[-1] and cur[0] in "\"'":
        cur = cur[1:-1]
    groups = [g.strip() for g in cur.split(";") if g.strip()]
    for i, g in enumerate(groups):
        lhs, eq, mode = g.partition("=")
        if eq and mode.replace(" ", "").lower() == "n,b":
            groups[i] = f"{lhs.strip().rstrip(',')},{names}={mode.strip()}"
            break
    else:
        groups.append(f"{names}=n,b")
    return raw[:m.start()] + f'WINEDLLOVERRIDES="{";".join(groups)}"' + raw[m.end():]


def _is_nago_optiscaler_link(path) -> bool:
    """True for a link NAGO put in a game folder while OptiScaler runs there.
    Those are NAGO's own, not a mod the game folder ships."""
    try:
        return (os.path.islink(path)
                and os.readlink(path).startswith(str(OPTISCALER_HOME) + os.sep))
    except OSError:
        return False


def find_proxy_dlls(folders) -> list:
    """_PROXY_DLLS present in `folders` (names, no ".dll"), in list order,
    then any _PROXY_COMPANIONS that share a folder with one of them.
    Reads directory listings only."""
    found = set()
    for f in folders:
        here = set()
        try:
            with os.scandir(f) as it:
                for e in it:
                    n = e.name.lower()
                    if n.endswith(".dll") and e.is_file() and not _is_nago_optiscaler_link(e.path):
                        here.add(n[:-4])
        except OSError:
            continue
        hooks = here.intersection(_PROXY_DLLS)
        if hooks:
            found |= hooks | here.intersection(_PROXY_COMPANIONS)
    return [d for d in _PROXY_DLLS + _PROXY_COMPANIONS if d in found]


# Unreal Engine keeps the real exe (and so the mods) here, under the game's
# own folder or the install root — beside a small starter exe at the root.
_UE_BIN_DIRS = ("Win64", "Win32", "WinGDK")


def _has_exe(folder) -> bool:
    try:
        with os.scandir(folder) as it:
            return any(e.name.lower().endswith(".exe") and e.is_file() for e in it)
    except OSError:
        return False


def game_bin_folders(root, exe_dir: str = "", depth: int = 2, limit: int = 100) -> list:
    """Folders where a game's exe — and so its mod-loader DLLs — can sit:
    `exe_dir` (the entry's own), then under `root` every folder holding an
    .exe down to `depth` levels, read breadth-first (an asset tree is never
    entered below that depth), plus Unreal's <root>[/<game>]/Binaries/Win64.
    `limit` caps the folders listed — a safety ceiling; real installs need
    about ten. Reads directory listings only; never creates anything."""
    out = []

    def _add(d):
        d = str(d)
        if d not in out:
            out.append(d)

    if exe_dir:
        _add(exe_dir)
    if not root:
        return out
    queue, seen, top = [(str(root), 0)], 0, []
    while queue and seen < limit:
        d, lv = queue.pop(0)
        seen += 1
        try:
            with os.scandir(d) as it:
                ents = list(it)
        except OSError:
            continue
        if any(e.name.lower().endswith(".exe") and e.is_file() for e in ents):
            _add(d)
        dirs = [e.path for e in ents if e.is_dir(follow_symlinks=False)]
        if lv == 0:
            top = dirs
        if lv < depth:
            queue.extend((p, lv + 1) for p in dirs)
    for base in [str(root)] + top:
        for sub in _UE_BIN_DIRS:
            d = os.path.join(base, "Binaries", sub)
            if os.path.isdir(d) and _has_exe(d):
                _add(d)
    return out


def is_wine_prefix(path) -> bool:
    """Heuristic: does `path` look like an actual Wine prefix root? A booted
    prefix always has a drive_c/ directory and a system.reg file. Used to
    soft-warn (not hard-block) when the user browses for an existing prefix
    and picks something that's almost certainly not one (e.g. the install
    folder or a parent dir). Never raises."""
    try:
        p = Path(path)
        return (p / "drive_c").is_dir() and (p / "system.reg").is_file()
    except Exception:
        return False


def _trash_or_delete_path(path) -> str:
    """Move `path` to the desktop's real trash (Delete-key equivalent) instead
    of a hard rmtree — restorable from the user's own file manager, no NAGO
    trash management needed. Tries gio (DE-agnostic, gvfs); falls back to a
    genuine hard-delete if gio isn't available. Returns which path was used,
    for logging: "gio" | "rmtree" | "failed"."""
    import shutil as _shutil
    p = str(path)
    gio_bin = shutil.which("gio")
    if gio_bin:
        try:
            r = subprocess.run([gio_bin, "trash", "-f", p],
                                capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                return "gio"
            _NAGOLog.session(f"[trash] gio trash failed ({r.returncode}): {r.stderr.strip()}")
        except Exception as e:
            _NAGOLog.session(f"[trash] gio trash raised: {e}")
    try:
        _shutil.rmtree(p)
        _NAGOLog.session(f"[trash] gio unavailable — hard-deleted {p}")
        return "rmtree"
    except Exception as e:
        _NAGOLog.session(f"[trash] hard-delete also failed for {p}: {e}")
        return "failed"


# ── Locked folders ──────────────────────────────────────────────────────────
# A folder in the prefix (or the game's) that your user can't write breaks
# store launchers and their updaters in confusing ways: the Rockstar Games
# Launcher's folder once came up locked — orange lock in the file manager.
# The usual cause: something ran as root against the prefix (sudo winetricks,
# a root file manager); less often the folder is yours with its write bit off. The check only reads (a few hundred stat calls) and
# says which it is, so the cause is still visible before anything is fixed.
_LOCK_SCAN_DEPTH = 3        # drive_c/Program Files (x86)/Rockstar Games/Launcher
_LOCK_SCAN_MAX = 3000       # stop after this many folders, whatever the depth
_LOCK_REPORT_MAX = 5


def _lock_problem(p: Path, uid: int) -> str:
    """'' when your user can use the folder, else why not: 'root' / 'other'
    (owned by someone else) or 'readonly' (yours, write bits gone). Owner
    alone isn't a problem: a Windows (NTFS) drive often shows everything as
    root's while you can still write it."""
    try:
        if os.access(p, os.R_OK | os.W_OK | os.X_OK):
            return ""
        st = p.stat()
    except OSError:
        return ""
    if st.st_uid != uid:
        return "root" if st.st_uid == 0 else "other"
    return "readonly"


def find_locked_folders(pfx: str, game_dir: str = "") -> list:
    """Folders under the prefix's program folders and the game folder that
    your user doesn't own or can't write. Only the topmost of a locked tree
    is listed (its contents are skipped). [(path, kind), …], at most
    _LOCK_REPORT_MAX. Never raises."""
    uid = os.getuid()
    roots = []
    dc = Path(pfx) / "drive_c" if pfx else None
    if dc is not None and dc.is_dir():
        roots += [dc / "Program Files", dc / "Program Files (x86)", dc / "ProgramData"]
        roots += [u / "AppData" for u in (dc / "users").glob("*")
                  if u.name not in ("Public",) and not u.is_symlink()]
    if game_dir:
        roots.append(Path(game_dir))
    found, seen, budget = [], set(), [_LOCK_SCAN_MAX]

    def walk(d: Path, depth: int):
        if budget[0] <= 0 or len(found) >= _LOCK_REPORT_MAX:
            return
        budget[0] -= 1
        try:
            key = os.path.realpath(d)
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        kind = _lock_problem(d, uid)
        if kind:
            found.append((str(d), kind))
            return
        if depth <= 0:
            return
        try:
            subs = [e for e in os.scandir(d) if e.is_dir(follow_symlinks=False)]
        except OSError:
            return
        for e in subs:
            walk(Path(e.path), depth - 1)

    try:
        for r in roots:
            if r.is_dir() and not r.is_symlink():
                walk(r, _LOCK_SCAN_DEPTH)
    except Exception:
        pass
    return found


def log_locked_folders(pfx: str, game_dir: str = "") -> None:
    """find_locked_folders → one launch-log warning per folder, with the fix."""
    for path, kind in find_locked_folders(pfx, game_dir):
        q = "'" + path.replace("'", "'\\''") + "'"
        if kind in ("root", "other"):
            who = "root" if kind == "root" else "another user"
            _NAGOLog.launch(f"[warn] locked folder  {path} — owned by {who}, so the "
                            f"game/launcher can't change it (something ran with sudo?). "
                            f"Fix: sudo chown -R \"$USER:$USER\" {q}")
        else:
            _NAGOLog.launch(f"[warn] locked folder  {path} — yours, but its write "
                            f"permission is off. Fix: chmod -R u+rwX {q}")
