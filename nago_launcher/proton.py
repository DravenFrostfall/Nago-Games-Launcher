"""Finding and naming Proton/Wine installs, and resolving a game's Proton choice and folder."""

import datetime
import re
import shutil
import subprocess
from pathlib import Path

from PyQt6.QtCore import Qt

from .common import XDG_DATA
from .logs import _NAGOLog
from .gog import SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL


_proton_installations_cache: list[dict] | None = None  # None = not scanned yet
_proton_cache_sig: tuple | None = None  # see _proton_scan_signature


# ── Proton Scanner ─────────────────────────────────────────────────────────────
def _proton_short_version(proton_dir: Path) -> str:
    """Read the numeric version portion from a Proton build's `version` file
    (root or files/version). Returns e.g. '10-15' for 'GE-Proton10-15' —
    the name prefix is stripped since the combo label already carries the
    flavor. Returns '' when there is no version file, the file only holds a
    unix timestamp, or the token has no digits. Deliberately NO dir-name
    fallback — a missing version simply isn't shown."""
    for vf in (proton_dir / "version", proton_dir / "files" / "version"):
        try:
            if not vf.exists():
                continue
            toks = vf.read_text(errors="ignore").strip().split()
            if not toks:
                return ""
            v = toks[-1]
            # Version files are 'TIMESTAMP name' — a single all-digit token
            # means the name part is absent, leaving only the timestamp.
            if v.isdigit() and len(v) >= 8:
                return ""
            m = re.search(r"\d", v)
            if not m:
                return ""
            return v[m.start():]
        except Exception:
            return ""
    return ""


def find_system_wine() -> "dict | None":
    """Locate the system's own Wine (distro package, e.g. `dnf install wine`),
    as distinct from any Wine bundled inside a Proton build.

    PATH-only by design: unlike Proton, which genuinely accrues multiple
    parallel installs (Steam, GE-Proton per-game pins, manual drops),
    system Wine is normally the one package-manager install on PATH. Scanning
    /opt or other manual locations can be added later if that stops holding.

    Returns {"label": ..., "wine": <path>, "wine64": <path or "">} or None if
    no `wine` binary is found. Result is NOT cached — unlike Proton installs,
    a system Wine package can be installed/removed/updated between dialog
    opens without an explicit rescan action, and the check is cheap (PATH
    lookup + one subprocess), so there's no benefit to caching it.
    """
    wine_bin = shutil.which("wine")
    if not wine_bin:
        return None
    wine64_bin = shutil.which("wine64") or ""
    version = ""
    try:
        _r = subprocess.run([wine_bin, "--version"], capture_output=True,
                            text=True, timeout=5)
        if _r.returncode == 0:
            version = _r.stdout.strip().removeprefix("wine-")
    except Exception:
        pass
    label = f"System Wine ({version})" if version else "System Wine"
    return {"label": label, "wine": wine_bin, "wine64": wine64_bin}


_PROTON_ARCH_RE = re.compile(r"x86_64(?:_v\d)?", re.I)


def _proton_family(name: str) -> str:
    """Family key for matching a missing build to an installed relative:
    letters only, with version digits, the x86_64[_vN] arch tag's digits and
    the word 'latest' dropped. 'GE-Proton10-14' and 'GE-Proton Latest' ->
    'geproton'; 'Proton-CachyOS Latest-x86_64_v3' -> 'protoncachyosxv';
    'Proton 9.0' -> 'proton'."""
    n = re.sub(r"\blatest\b", "", name.lower())
    n = _PROTON_ARCH_RE.sub("xv", n)
    return re.sub(r"[^a-z]+", "", re.sub(r"\d+", "", n))


def _proton_name_version(name: str) -> tuple:
    """Digit groups of a build's folder name as an int tuple, arch tag
    excluded: 'GE-Proton10-14' -> (10, 14). () when the name has none."""
    return tuple(int(d) for d in re.findall(r"\d+", _PROTON_ARCH_RE.sub("", name)))


# Combo item roles for two-column rows: the popup draws DETAIL right-aligned
# and muted next to the name; DETAIL_WARN paints it in the warning colour;
# FAM groups Proton builds by family. The closed combo shows the DisplayRole,
# which is "name  —  detail" (same separator the Steam/GOG combos use).
_COMBO_DETAIL_ROLE      = Qt.ItemDataRole.UserRole + 41
_COMBO_DETAIL_WARN_ROLE = Qt.ItemDataRole.UserRole + 42
_COMBO_FAM_ROLE         = Qt.ItemDataRole.UserRole + 43
_COMBO_PAIR_ROLE        = Qt.ItemDataRole.UserRole + 44   # (link path, target path) of a merged row


def _merge_latest_links(installs: list) -> list:
    """[(inst, target_inst_or_None)]: a 'Latest' entry and the build it is
    are one choice in the list, not two identical rows. Two shapes:
      • a link (ProtonPlus / ProtonUp: 'GE-Proton Latest' -> GE-Proton11-16)
        — matched by the folder it resolves to;
      • a real folder kept up to date in place (some updaters copy instead
        of linking) — matched by an identical `version` file in the same
        family.
    The Latest row stays (its path follows the next update); the build's own
    row is dropped and lends it its version name. When the next build lands,
    Latest moves on and the old build shows as its own row again."""
    def _ver(inst):
        try:
            return (Path(inst["path"]).parent / "version").read_text(errors="replace").strip()
        except OSError:
            return ""
    real, by_ver = {}, {}
    for inst in installs:
        d = Path(inst["path"]).parent
        try:
            if d.is_symlink():
                continue
            real[str(d.resolve())] = inst
        except OSError:
            continue
        if "latest" not in d.name.lower():
            v = _ver(inst)
            if v:
                by_ver.setdefault((inst.get("fam", 5), v), inst)
    pair, drop = {}, set()
    for inst in installs:
        d = Path(inst["path"]).parent
        tgt = None
        try:
            if d.is_symlink():
                tgt = real.get(str(d.resolve()))
            elif "latest" in d.name.lower():
                v = _ver(inst)
                tgt = by_ver.get((inst.get("fam", 5), v)) if v else None
        except OSError:
            tgt = None
        if tgt is not None and tgt is not inst and id(tgt) not in pair:
            pair[id(inst)] = tgt
            drop.add(id(tgt))
    return [(i, pair.get(id(i))) for i in installs if id(i) not in drop]
_COMBO_SEP              = "  —  "
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _proton_pretty(folder: str, ver: str = "") -> tuple:
    """Readable (name, detail, family_rank) for a Proton build folder.

    'Proton-CachyOS Latest-x86_64_v3' + '11.0-20261015-slr' ->
    ('CachyOS 11.0', 'latest · 15 Oct · v3 · SLR', 2). 'GE-Proton10-14' ->
    ('GE-Proton 10-14', '', 0). 'Proton 9.0 (Beta)' + '9.0-4f' ->
    ('Proton 9.0-4f', 'beta', 1). Only known families are renamed (GE, Valve,
    CachyOS, Wineland, UMU); anything else keeps its folder name, with the
    version appended if the name lacks it, rank 5. The plain x86_64 target is dropped (it's the
    default); x86_64_vN shows as vN because a v3 build needs AVX2. A
    YYYYMMDD stamp shows as '15 Oct', with the year only when it isn't the
    current one."""
    f = (folder or "").strip()
    fl = f.lower()
    src = (ver or "").strip()
    both = f"{fl} {src.lower()}"
    tags = []
    m = re.search(r"x86[_-]?64[_-]v(\d)", both)
    if m:
        tags.append(f"v{m.group(1)}")
    if re.search(r"(?<![a-z])slr(?![a-z])", both):
        tags.append("SLR")
    latest = re.search(r"(?<![a-z])latest(?![a-z])", fl) is not None

    if "cachyos" in fl:
        rank, base = 2, "CachyOS"
    elif "wineland" in fl:
        rank, base = 3, "Wineland"
    elif re.search(r"(?<![a-z])ge(?![a-z])", fl):
        rank, base = 0, "GE-Proton"
    elif re.match(r"umu[\s_-]*proton", fl):
        rank, base = 4, "UMU-Proton"
    elif "proton" in fl and "experimental" in fl:
        rank, base = 1, "Proton Experimental"
    elif "proton" in fl and "hotfix" in fl:
        rank, base = 1, "Proton Hotfix"
    elif re.match(r"proton[\s_-]*\d", fl):
        mv = re.match(r"proton[\s_-]*(\d+(?:\.\d+)?)", fl)
        rank, base = 1, "Proton"
        if not src:
            src = mv.group(1)           # no version file: the folder's number
        if "beta" in fl:
            tags.append("beta")
    else:
        # Unknown family: folder name as-is, version appended when the name
        # doesn't already carry it — same "version in the name" rule.
        if src and re.sub(r"[^a-z0-9]", "", src.lower()) not in re.sub(r"[^a-z0-9]", "", fl):
            return f"{f} {src}", "", 5
        return f, "", 5

    # Version: the build's version file first, else digits left in the
    # folder name once the family words are gone.
    v = src
    if not v:
        rest = re.sub(r"(?i)(?<![a-z])(proton|ge|cachyos|wineland|umu|latest|"
                      r"experimental|hotfix|beta)(?![a-z])", " ", f)
        rest = re.sub(r"(?i)x86[_-]?64(?:[_-]v\d)?", " ", rest)
        mv = re.search(r"\d[\w.\-]*", rest)
        v = mv.group(0) if mv else ""
    v = re.sub(r"(?i)[-_.]?x86[_-]?64(?:[_-]v\d)?", "", v)
    v = re.sub(r"(?i)[-_.]?(?<![a-z])slr(?![a-z])", "", v).strip("-_. ")
    date = ""
    # Optional trailing letter: Experimental hotfix builds stamp e.g.
    # "11.0-20261027b"; the letter is dropped with the date.
    md = re.search(r"(?:^|[-_.])(20\d{2})(\d{2})(\d{2})[a-z]?(?=$|[-_.])", v)
    if md:
        y, mo, d = int(md.group(1)), int(md.group(2)), int(md.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            date = f"{d} {_MONTHS[mo - 1]}"
            if y != datetime.date.today().year:
                date += f" {y}"
            v = (v[:md.start()] + v[md.end():]).strip("-_. ")
    # Name carries the version so builds of one family are told apart in the
    # main text ("GE-Proton 11-12"); the detail column holds only extras.
    name = f"{base} {v}" if v else base
    detail = " · ".join(x for x in (["latest"] if latest else []) + [date] + tags if x)
    return name, detail, rank


def _proton_build_time(proton_dir: Path) -> float:
    """When a build was made, for newest-first ordering. Proton's `version`
    file starts with the build's unix timestamp; when it doesn't, the file's
    own mtime, then the proton script's, stand in. 0 when nothing is
    readable."""
    for vf in (proton_dir / "version", proton_dir / "files" / "version"):
        try:
            toks = vf.read_text(errors="ignore").split()
        except OSError:
            continue
        if toks and toks[0].isdigit() and len(toks[0]) >= 9:
            return float(toks[0])
        try:
            return vf.stat().st_mtime
        except OSError:
            pass
    try:
        return (proton_dir / "proton").stat().st_mtime
    except OSError:
        return 0.0


def _proton_scan_roots() -> dict:
    """Every directory find_proton_installations() looks in, by kind. Shared
    with the cache check so the two can't scan different places.

    Steam libraries come from each Steam install (host and Flatpak) plus the
    extra libraries its libraryfolders.vdf lists (other drives)."""
    flatpak_root = (Path.home() / ".var" / "app" / "com.valvesoftware.Steam"
                    / "data" / "Steam")
    steam_roots = [
        Path.home() / ".steam" / "steam",
        XDG_DATA / "Steam",
        Path("/usr/share/steam"),
        flatpak_root,
    ]
    vdfs = []
    for root in list(steam_roots):
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.exists():
            continue
        vdfs.append(vdf)
        try:
            for line in vdf.read_text(errors="ignore").splitlines():
                line = line.strip()
                if '"path"' in line.lower():
                    parts = line.split('"')
                    if len(parts) >= 4:
                        extra = Path(parts[3])
                        if extra not in steam_roots:
                            steam_roots.append(extra)
        except Exception as e:
            _NAGOLog.session(f"[warn] find_proton_installations: failed to parse libraryfolders.vdf at {vdf}: {e}")
    return {
        "steam_common": [r / "steamapps" / "common" for r in steam_roots],
        "compat": [
            Path.home() / ".steam" / "root" / "compatibilitytools.d",
            XDG_DATA / "Steam" / "compatibilitytools.d",
            flatpak_root / "compatibilitytools.d",
            Path("/usr/share/steam/compatibilitytools.d"),
            Path("/usr/local/share/steam/compatibilitytools.d"),
        ],
        "manual": [
            XDG_DATA / "proton",
            Path.home() / ".proton",
            Path("/opt/proton"),
            Path("/opt/GE-Proton"),
            Path("/opt/Proton"),
        ],
        "vdf": vdfs,
    }


def _proton_scan_signature(roots: dict, installs: list) -> tuple:
    """Cheap fingerprint of everything the scan depends on: the mtime of each
    scanned directory (changes when a build is added, removed or renamed, or a
    'Latest' link is repointed), each libraryfolders.vdf, and each found
    build's folder and version file (an in-place update of a real 'Latest'
    folder). A dozen or two stat() calls — no directory listing."""
    def _mt(p: Path):
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return None
    dirs = (roots["steam_common"] + roots["compat"] + roots["manual"]
            + roots["vdf"])
    sig = [(str(d), _mt(d)) for d in dirs]
    for inst in installs:
        d = Path(inst["path"]).parent
        sig.append((str(d), _mt(d), _mt(d / "version")))
    return tuple(sig)


def find_proton_installations() -> list[dict]:
    """
    Scan common locations for Proton installations.
    Returns a list of dicts: {label, path, ts}  where path is the 'proton'
    executable and ts the build time used for ordering.

    Labels carry no location suffixes — where a build was found is trivia
    (umu just needs PROTONPATH). Rolling installs whose directory name hides
    the real version (e.g. 'Proton-GE Latest') get the version number from
    the build's `version` file appended, e.g. 'Proton-GE Latest (10-15)';
    pinned installs like 'GE-Proton10-14' stay bare since the number is
    already in the name. Duplicate copies of the same build across sources
    (host / Flatpak / system compatibilitytools.d) collapse to one entry —
    first found wins by scan order below. A genuinely different build hiding
    under a duplicate name is reachable via Custom path.

    Paths keep a symlinked build folder as the link, not its target: a
    'GE-Proton Latest' link to GE-Proton10-15 is stored as '.../GE-Proton
    Latest/proton', so a game set to it follows the link when it moves on to
    the next build. Resolving it used to pin the game to 10-15 for good and
    hide GE-Proton10-15 itself as a "duplicate". Only the directories above
    the build are resolved, so ~/.steam/root and ~/.local/share/Steam
    spellings of one folder still collapse.

    Ordered newest build first, across all families (_proton_build_time).

    Cached, and re-scanned automatically when anything it depends on changes
    on disk (_proton_scan_signature) — a build installed or deleted while NAGO
    is open shows up or disappears without pressing Rescan. Rescan still
    forces it via _invalidate_proton_cache().
    """
    global _proton_installations_cache, _proton_cache_sig
    roots = _proton_scan_roots()
    if (_proton_installations_cache is not None and _proton_cache_sig ==
            _proton_scan_signature(roots, _proton_installations_cache)):
        return _proton_installations_cache
    found      = []
    seen       = set()   # canonical proton-exe paths
    seen_real  = set()   # fully resolved targets — for alias-only sources
    seen_names = set()   # normalized labels — collapses same-named copies

    def _norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", s.lower())

    def _add(label: str, proton_exe: Path, alias: bool = False):
        # alias=True: /usr/bin/proton and $PATH entries, which are links to
        # a build already listed far more often than builds of their own.
        # Resolve only ABOVE the build folder — the build folder itself may be
        # a 'Latest' link that must stay a link. Alias sources are files
        # (/usr/bin/proton), so for them that's the containing directory.
        try:
            if alias:
                canon = proton_exe.parent.resolve() / proton_exe.name
            else:
                build = proton_exe.parent
                canon = build.parent.resolve() / build.name / proton_exe.name
        except OSError:
            return
        key = str(canon)
        if key in seen or not canon.exists():
            return
        real = str(canon.resolve())
        if alias and real in seen_real:
            return
        nl = _norm(label)
        if nl in seen_names:
            return
        seen.add(key)
        seen_real.add(real)
        seen_names.add(nl)
        # Append the version number when the label doesn't already carry it.
        # A label already ending in brackets ('Proton 9.0 (Beta)') takes it
        # inside them rather than growing a second pair.
        ver = _proton_short_version(canon.parent)
        _pn, _pd, _pr = _proton_pretty(label, ver)
        if ver and _norm(ver) not in nl:
            if label.endswith(")"):
                label = f"{label[:-1]}, {ver})"
            else:
                label = f"{label} ({ver})"
        found.append({"label": label, "path": key,
                      "ts": _proton_build_time(canon.parent),
                      "name": _pn, "detail": _pd, "fam": _pr})

    def _iter_dirs(loc: Path):
        try:
            return sorted(e for e in loc.iterdir() if e.is_dir())
        except OSError:
            return []

    # ── Steam libraries (host, Flatpak, extra library folders) ─────────────────
    # Valve's own Proton builds live in steamapps/common next to games; only
    # folders with "proton" in the name are candidates, and _add drops the
    # ones without a proton script (EasyAntiCheat / BattlEye runtimes).
    for steamapps in roots["steam_common"]:
        for entry in _iter_dirs(steamapps):
            if "proton" in entry.name.lower():
                _add(entry.name, entry / "proton")

    # ── compatibilitytools.d (ProtonUp-Qt, manual drops, distro packages) ──────
    # No "(GE)"/"(System)" suffixes — the tag marked the source directory, not
    # the build flavor, and mislabeled non-GE builds (e.g. "Proton-CachyOS
    # Latest (GE)"). Same-named copies across locations dedupe in _add.
    for loc in roots["compat"]:
        for entry in _iter_dirs(loc):
            _add(entry.name, entry / "proton")

    # ── System-installed Proton (distro packages) ──────────────────────────────
    for p in (Path("/usr/bin/proton"), Path("/usr/local/bin/proton")):
        _add(f"System Proton ({p})", p, alias=True)

    # ── Non-Steam manual installs ──────────────────────────────────────────────
    for loc in roots["manual"]:
        if not loc.exists():
            continue
        # loc itself might be a Proton root (contains 'proton' script)
        if (loc / "proton").exists():
            _add(loc.name, loc / "proton")
        else:
            # or a directory containing multiple Proton versions
            for entry in _iter_dirs(loc):
                _add(entry.name, entry / "proton")

    # ── proton on $PATH (any package manager / custom install) ────────────────
    _proton_on_path = shutil.which("proton")
    if _proton_on_path:
        _add("System Proton (PATH)", Path(_proton_on_path), alias=True)

    # Newest build first, whatever its family or name; label breaks ties
    # (a 'Latest' link and its target share a build time).
    found.sort(key=lambda e: (-e["ts"], e["label"].lower()))

    _proton_installations_cache = found
    _proton_cache_sig = _proton_scan_signature(roots, found)
    return found


def _invalidate_proton_cache():
    """Force find_proton_installations() to rescan on next call."""
    global _proton_installations_cache, _proton_cache_sig
    _proton_installations_cache = None
    _proton_cache_sig = None


def proton_directory(value: str) -> str:
    """Convert an installed proton script to its build folder, preserving auto choices."""
    if not value or value in (UMU_DEFAULT_SENTINEL, "GE-Proton", SYSTEM_WINE_SENTINEL):
        return value
    path = Path(value).resolve()
    if path.is_file() and path.name == "proton":
        return str(path.parent)
    return str(path) if path.is_dir() else value


def umu_proton_arg(value: str) -> str:
    """Called after the System Wine branch and missing-build resolution."""
    return proton_directory(value) or "GE-Proton"


def _proton_value_is_missing(value: str) -> bool:
    """True when a stored Proton selection is a filesystem path that no
    longer exists (a pinned build that was deleted). Codenames, sentinels
    and empty values are never 'missing'."""
    v = (value or "").strip()
    if not v or not (v.startswith("/") or v.startswith("~")):
        return False
    return not Path(v).expanduser().exists()


def _proton_missing_label(value: str) -> str:
    """Folder name of a stored Proton path, for '(missing)' displays."""
    p = Path((value or "").strip())
    return (p.parent.name if p.name == "proton" else p.name) or str(p)


def _closest_proton_install(missing: str) -> "dict | None":
    """The installed build closest to a missing one, within its family
    (_proton_family). For a missing 'Latest' build, or a name without a
    version, that is the family's newest build. Otherwise the nearest newer
    version wins (10-14 missing, 10-15 and 10-20 installed -> 10-15), and
    with nothing newer, the nearest older one. None when no installed build
    shares the family."""
    name = _proton_missing_label(missing)
    fam = _proton_family(name)
    if not fam:
        return None
    cands = [i for i in find_proton_installations()
             if _proton_family(_proton_missing_label(i["path"])) == fam]
    if not cands:
        return None
    want = _proton_name_version(name)
    if not want or "latest" in name.lower():
        return max(cands, key=lambda i: i["ts"])
    keyed = [(_proton_name_version(_proton_missing_label(i["path"])), i)
             for i in cands]
    newer = [k for k in keyed if k[0] >= want]
    if newer:
        return min(newer, key=lambda k: k[0])[1]
    return max(keyed, key=lambda k: k[0])[1]


def resolve_proton_value(value: str, config: "dict | None" = None) -> tuple[str, str]:
    """Turn a stored Proton selection into one that can run. Returns
    (value, note); note is "" when the value is used as-is, else a one-line
    explanation for the launch log.

    Only a deleted pinned build is rewritten. Fallback order: the closest
    installed build of the same family, else the Settings default (when it
    is itself usable), else GE-Proton. Without this the dead path went to umu
    as if it were a codename like 'GE-Proton', and umu either failed or ran
    some other Proton than the one shown."""
    v = (value or "").strip()
    if not _proton_value_is_missing(v):
        return value, ""
    gone = _proton_missing_label(v)
    near = _closest_proton_install(v)
    if near:
        return near["path"], f"{gone} missing → closest match {near['label']}"
    dflt = ((config or {}).get("default_proton", "") or "").strip()
    if dflt and dflt != v and not _proton_value_is_missing(dflt):
        return dflt, f"{gone} missing → Settings default"
    return "GE-Proton", f"{gone} missing → GE-Proton (auto · latest)"


def starting_proton(value: str, config: "dict | None" = None) -> str:
    """The Proton a new entry starts with, from a value it borrows (the
    Settings default, a launcher Utility's or a prefix owner's Proton). A
    borrowed build that was deleted becomes what a launch would use, so Add
    Game never lists a Missing build the new entry never had. Edit Game
    keeps showing an entry's own deleted build: that one it did have."""
    return resolve_proton_value(value, config)[0]


# ── Steam library scanner ─────────────────────────────────────────────────────
def _resolve_game_folder(game: dict) -> str:
    """Return the on-disk game folder path for any game type, or '' if unresolvable.

    Native / Proton / GOG: exe_path.parent.
    Steam: scan Steam libraries for appmanifest_<appid>.acf and read installdir,
           returning <library>/steamapps/common/<installdir>.
    """
    from .processes import find_steam_libraries  # late import: processes imports this module
    gt  = (game.get("game_type") or "").strip()
    exe = (game.get("exe_path") or "").strip()

    if gt in ("native", "proton", "gog"):
        if exe:
            p = Path(exe).parent
            if p.exists():
                return str(p)
        return ""

    if gt == "steam":
        appid = exe  # exe_path stores the appid for Steam-type games
        if not appid:
            return ""
        installdir_re = re.compile(r'^\s*"installdir"\s+"(.+)"\s*$')
        for lib in find_steam_libraries():
            manifest = lib / "steamapps" / f"appmanifest_{appid}.acf"
            if not manifest.exists():
                continue
            try:
                for line in manifest.read_text(errors="ignore").splitlines():
                    m = installdir_re.match(line)
                    if m:
                        folder = lib / "steamapps" / "common" / m.group(1)
                        if folder.exists():
                            return str(folder)
            except Exception as e:
                _NAGOLog.session(f"[warn] _resolve_game_folder: failed to parse {manifest.name}: {e}")
        return ""

    return ""
