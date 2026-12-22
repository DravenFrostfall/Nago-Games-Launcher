"""ReShade managed by NAGO: one download shared by every game, linked next to
a game's exe only while that game runs.

Layout:
  RESHADE_HOME/versions/<version>/standard/  ReShade32.dll + ReShade64.dll
  RESHADE_HOME/versions/<version>/addon/     the same with add-on support
  RESHADE_HOME/compiler/                     Microsoft's shader compiler
  RESHADE_HOME/effects/                      effects shared by all games. NAGO
                                             owns only the _PACKS folders in it,
                                             the rest is the user's
  RESHADE_GAMES/<game id>/                   that game's ReShade.ini, presets,
                                             screenshots and log

The links go into the same record as OptiScaler's (optiscaler.py,
deployed.json), so one cleanup takes both out and handles crashes, Steam and
offline drives for both. ReShade itself writes nothing to the game folder:
RESHADE_BASE_PATH_OVERRIDE points it at RESHADE_GAMES/<id>.
"""
import hashlib
import io
import os
import re
import shutil
import struct
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from PyQt6.QtCore import pyqtSignal

from . import optiscaler as opti
from .common import RESHADE_GAMES, RESHADE_HOME, _requests
from .config import merge_save_config, read_config
from .logs import _NAGOLog
from .prefix import slugify
from .processes import _DX_APIS, _DX_RULES
from .threads import _NAGOThread

# The names ReShade can be loaded under. Vulkan games need a Vulkan layer
# instead, which Proton's own vulkan-1.dll ignores. See TODO.md for the way in.
LOAD_NAMES = ("dxgi.dll", "d3d9.dll", "d3d10.dll", "d3d11.dll", "d3d12.dll", "opengl32.dll")
# It also runs under these. Not offered, but a ReShade the user installed may
# use one (reshade_plan looks for it).
_RARE_NAMES = ("dinput8.dll", "dinput.dll", "ddraw.dll", "d3d10_1.dll", "d2d1.dll")
EDITIONS = {"standard": "Standard", "addon": "Add-on"}

# The tag list is what ReShade's own installer checks for updates. The files
# themselves are only on reshade.me.
_TAGS_API = "https://api.github.com/repos/crosire/reshade/tags"
_SETUP_URL = "https://reshade.me/downloads/ReShade_Setup_{version}{suffix}.exe"
_SUFFIX = {"standard": "", "addon": "_Addon"}
_DLLS = ("ReShade32.dll", "ReShade64.dll")
_VERSIONS = RESHADE_HOME / "versions"
_COMPILER = RESHADE_HOME / "compiler"
_MAX_DOWNLOAD = 200 << 20
EFFECTS_DIR = RESHADE_HOME / "effects"
# The two packs ReShade's installer has ticked by default.
_PACKS = (
    ("Standard effects", "https://github.com/crosire/reshade-shaders/archive/slim.zip"),
    ("SweetFX", "https://github.com/CeeJayDK/SweetFX/archive/master.zip"),
)
# ReShade compiles its effects with Microsoft's compiler. Wine's stand-in
# fails on many of them. Mozilla ships these redistributable copies with its
# own build tool; pinned, so a changed file is refused.
_FXC = "https://raw.githubusercontent.com/mozilla/fxc2/807d26f4e4e9e9d0d0d6c1e05493b28eafb20e91/dll/"
_COMPILERS = {
    64: ("d3dcompiler_47.dll", "4432bbd1a390874f3f0a503d45cc48d346abc3a8c0213c289f4b615bf0ee84f3"),
    32: ("d3dcompiler_47_32.dll", "2ad0d4987fc4624566b190e747c9d95038443956ed816abfd1e2d389b5ec0851"),
}


# ── The saved choice ──────────────────────────────────────────────────────────
def parse_setting(value: str) -> tuple:
    """'' (off), or 'standard:auto' / 'addon:d3d9.dll' → (edition, name)."""
    edition, _, name = (value or "").strip().partition(":")
    if edition not in EDITIONS:
        return "", "auto"
    return edition, name if name in LOAD_NAMES else "auto"


def make_setting(edition: str, name: str = "auto") -> str:
    return f"{edition}:{name or 'auto'}" if edition in EDITIONS else ""


# ── What is installed ─────────────────────────────────────────────────────────
def _version_ok(folder: Path) -> bool:
    return all((folder / e / dll).is_file() for e in EDITIONS for dll in _DLLS)


def get_reshade_version() -> str:
    version = str(read_config("reshade_version") or "")
    # It becomes a folder name: nothing but digits and dots.
    if not re.fullmatch(r"\d+(\.\d+)+", version) or not _version_ok(_VERSIONS / version):
        return ""
    return version


def _compiler_file(bits: int) -> Path:
    return _COMPILER / _COMPILERS[bits][0]


# ── Download ──────────────────────────────────────────────────────────────────
def _recent_versions() -> list:
    """Version numbers from ReShade's tags, newest first."""
    r = _requests().get(_TAGS_API, headers={"Accept": "application/vnd.github+json"},
                        params={"per_page": 30}, timeout=15)
    r.raise_for_status()
    found = [m[1] for t in (r.json() or [])
             if (m := re.fullmatch(r"v(\d+(?:\.\d+)+)", t.get("name", "")))]
    return sorted(found, key=lambda v: tuple(map(int, v.split("."))), reverse=True)


def _get(url: str, progress=None, label="") -> bytes:
    with _requests().get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0) or 0)
        data = bytearray()
        for chunk in r.iter_content(chunk_size=256 * 1024):
            data += chunk
            if len(data) > _MAX_DOWNLOAD:
                raise RuntimeError("the download is far bigger than expected")
            if total and progress:
                progress(f"{label}… {min(100, len(data) * 100 // total)}%")
        return bytes(data)


def _setup_dlls(setup: bytes) -> dict:
    """The two DLLs out of ReShade's installer, without running it. It carries
    a zip after its own program code, starting on a 512-byte boundary (that is
    how the installer finds it too)."""
    at = -1
    while (at := setup.find(b"PK\x03\x04", at + 1)) >= 0:
        if at % 512:
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(setup[at:])) as z:
                out = {name: z.read(name) for name in _DLLS}
        except (zipfile.BadZipFile, KeyError):
            continue
        if all(data[:2] == b"MZ" for data in out.values()):
            return out
    raise RuntimeError("ReShade's installer didn't contain the expected files")


def _install_version(progress) -> str:
    """Download the newest version, both editions. Returns its number."""
    versions = _recent_versions()
    if not versions:
        raise RuntimeError("no ReShade version was found")
    if get_reshade_version() == versions[0]:
        return versions[0]
    from requests import HTTPError
    # A tag can be up a while before its files are on the site.
    for version in versions[:3]:
        try:
            files = {e: _setup_dlls(_get(_SETUP_URL.format(version=version, suffix=_SUFFIX[e]),
                                         progress, f"Downloading {EDITIONS[e]}"))
                     for e in EDITIONS}
            break
        except HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise
    else:
        raise RuntimeError("reshade.me doesn't have the expected download")
    _VERSIONS.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".new-", dir=_VERSIONS))
    try:
        for edition, dlls in files.items():
            (work / edition).mkdir()
            for name, data in dlls.items():
                (work / edition / name).write_bytes(data)
        final = _VERSIONS / version
        if not _version_ok(final):
            shutil.rmtree(final, ignore_errors=True)
            work.replace(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    merge_save_config({"reshade_version": version})
    # Old versions go, except one a running game is linked to.
    with opti._deployment_lock():
        in_use = {x for rec in opti._load_state().values() if isinstance(rec, dict)
                  for x in rec.get("extras", [])}
        for d in _VERSIONS.iterdir():
            if d.is_dir() and d.name != version and str(d) not in in_use:
                shutil.rmtree(d, ignore_errors=True)
    return version


def _install_compiler(progress) -> None:
    for bits, (name, want) in _COMPILERS.items():
        dest = _compiler_file(bits)
        if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == want:
            continue
        data = _get(_FXC + name, progress, "Shader compiler")
        if hashlib.sha256(data).hexdigest() != want:
            raise RuntimeError(f"{name} failed its checksum")
        _COMPILER.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(dest)


def _install_pack(name: str, url: str, progress) -> None:
    """Unpack an effect pack's Shaders and Textures into its own folder."""
    data = _get(url, progress, name)
    EFFECTS_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".new-", dir=RESHADE_HOME))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > _MAX_DOWNLOAD:
                raise RuntimeError("the pack is far bigger than expected")
            for info in z.infolist():
                parts = PurePosixPath(info.filename).parts[1:]      # drop "<repo>-<branch>/"
                if (info.is_dir() or not parts or ".." in parts or "\\" in info.filename
                        or not (parts[0] in ("Shaders", "Textures") or parts == ("LICENSE",))):
                    continue
                dest = work.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(z.read(info))
        if not any(work.rglob("*.fx")):
            raise RuntimeError(f"{name} has no effects in it")
        final = EFFECTS_DIR / name
        shutil.rmtree(final, ignore_errors=True)
        work.chmod(0o755)
        work.replace(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)


class ReShadeInstallWorker(_NAGOThread):
    """Downloads ReShade (both editions), the compiler and the effect packs."""
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def run(self):
        try:
            self.progress.emit("Checking…")
            _install_compiler(self.progress.emit)
            for name, url in _PACKS:
                try:
                    _install_pack(name, url, self.progress.emit)
                except Exception as exc:
                    # The copy from last time still works.
                    if not (EFFECTS_DIR / name).is_dir():
                        raise
                    _NAGOLog.session(f"[warn] ReShade effects not updated ({name}): {exc}")
            # Last: "installed" means everything above is there too.
            self.finished_ok.emit(_install_version(self.progress.emit))
        except Exception as exc:
            self.failed.emit(f"ReShade couldn't be downloaded: {exc}")


class ReShadeLatestVersionWorker(_NAGOThread):
    """Newest ReShade version, '' when the check failed."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            self.got_version.emit((_recent_versions() or [""])[0])
        except Exception:
            self.got_version.emit("")


# ── Which file and name a game needs ──────────────────────────────────────────
def pe_info(path) -> tuple:
    """(64, 32 or 0 when unreadable, the DLL names a Windows program imports)."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
            pe = struct.unpack_from("<I", head, 0x3C)[0]
            f.seek(pe)
            head = f.read(4096)
            if head[:4] != b"PE\0\0":
                return 0, set()
            count, opt_size = struct.unpack_from("<H12xH", head, 6)
            magic = struct.unpack_from("<H", head, 24)[0]
            bits = {0x10B: 32, 0x20B: 64}.get(magic, 0)
            if not bits:
                return 0, set()
            names = set()
            try:
                table = struct.unpack_from("<I", head, 24 + (104 if bits == 32 else 120))[0]
                sections = [struct.unpack_from("<4I", head, 24 + opt_size + 40 * i + 8)
                            for i in range(min(count, 96))]

                def read(rva, size):
                    for vsize, vaddr, rsize, raw in sections:
                        if vaddr <= rva < vaddr + max(vsize, rsize):
                            f.seek(raw + rva - vaddr)
                            return f.read(size)
                    return b""
                for i in range(512 if table else 0):
                    entry = read(table + 20 * i, 20)
                    if len(entry) < 20 or not any(entry):
                        break
                    name = read(struct.unpack_from("<I", entry, 12)[0], 64).split(b"\0")[0]
                    names.add(name.decode("ascii", "replace").lower())
            except struct.error:
                pass            # packed or damaged import table: the bits still hold
            return bits, names
    except (OSError, struct.error):
        return 0, set()


def _game_exe(game: dict, target: Path) -> Path:
    """The exe inside `target`: the entry's own, or Unreal's shipping exe when
    optiscaler_target_dir moved past a small starter."""
    exe = Path(game.get("exe_path") or "")
    if exe.parent == target:
        return exe
    return next((p for p in sorted(target.iterdir())
                 if p.name.lower().endswith("-shipping.exe")), exe)


_DX10_UP = {"dxgi.dll", "d3d10.dll", "d3d10_1.dll", "d3d11.dll", "d3d12.dll"}


def _last_apis(game: dict) -> set:
    """What the game drew with last time ("Game uses:" in Edit Game). The user
    may have switched it since, so this only ever suggests, never blocks."""
    if (game.get("dx_key") or "").split(":")[0] != _DX_RULES:
        return set()
    return {k for k in (game.get("dx_last") or game.get("dx_seen") or "").split(",") if k}


def unsupported_last(game: dict) -> str:
    """"Vulkan" when all the game used last time is something ReShade can't
    draw in, else ''."""
    seen = _last_apis(game)
    if seen & {"dx12", "dx11", "dx10", "dx9", "gl", "glvk"}:
        return ""
    return ", ".join(n for k, n in _DX_APIS if k in seen)


def auto_name(game: dict, imports=frozenset()) -> str:
    """File name ReShade should load as. Under any DirectX name it covers
    DirectX 9 to 12 (its dll_main), so the name only has to be one the game
    loads. What the exe itself asks for is always loaded, whichever API is
    picked in the game. Vulkan last time: still goes in, it may be DirectX now."""
    seen = _last_apis(game)
    if seen & {"dx12", "dx11", "dx10"}:
        return "dxgi.dll"
    if "dx9" in seen:
        return "dxgi.dll" if imports & _DX10_UP and "d3d9.dll" not in imports else "d3d9.dll"
    if seen & {"gl", "glvk"}:
        return "opengl32.dll"
    # DirectX first: plenty of DirectX 11 games import d3d9 as well.
    if imports & _DX10_UP:
        return "dxgi.dll"
    return next((name for name in ("d3d9.dll", "opengl32.dll") if name in imports), "dxgi.dll")


def _other_name(game: dict, imports) -> str:
    """The name to fall back to when a DirectX 10 to 12 game's dxgi.dll is
    taken, '' when nothing says which one the game would load."""
    seen = _last_apis(game)
    last = next((f"d3d{key[2:]}.dll" for key in ("dx12", "dx11", "dx10") if key in seen), "")
    # Those the exe asks for are always loaded, last time's only maybe.
    sure = sorted(imports & {"d3d11.dll", "d3d12.dll"})
    if not sure or last in sure:
        return last
    return sure[0] if last or len(sure) == 1 else ""


def describe_reshade(p: Path) -> str:
    """"ReShade 6.9.1 with add-on support" for a file that surely is ReShade,
    whoever put it there, else ''. Its label says so, and it has the export
    ReShade itself looks for to find another copy (dll_main.cpp)."""
    data = opti.read_program(p)
    if b"ReShadeVersion\0" not in data or opti.version_text(data, "ProductName") != "ReShade":
        return ""
    version = re.match(r"\d+(\.\d+)*", opti.version_text(data, "ProductVersion"))
    # The standard build says in its menu that its add-on support is limited.
    # Before ReShade 5 there were no add-ons.
    addon = b"ReShadeRegisterAddon\0" in data and b"only limited add-on functionality" not in data
    return "ReShade" + (f" {version[0]}" if version else "") + (" with add-on support" if addon else "")


def _own_files(folder: Path) -> dict:
    """The folder's own files by lower-case name: Wine ignores upper and lower
    case. NAGO's links don't count."""
    try:
        return {p.name.casefold(): p for p in folder.iterdir() if not opti._is_ours(p)}
    except OSError:
        return {}


def reshade_plan(game: dict, setting: str, *, with_optiscaler: bool = False,
                 proton_opti: str = "") -> dict:
    """What a launch would do, without touching the game folder:
    {'target', 'dll' (name it goes in as), 'bits', 'via' (OptiScaler loads
    it), 'blocker' (why it can't go in, or ''. Reads on from "ReShade won't
    load:"), 'own' (the ReShade already in the
    folder: NAGO's stays out whatever the name)}. proton_opti: the name Proton's own OptiScaler loads under."""
    edition, name = parse_setting(setting)
    plan = {"target": None, "dll": "", "bits": 64, "via": False, "blocker": "", "own": ""}
    target = opti.optiscaler_target_dir(game) if edition else None
    if target is None:
        return plan
    bits, imports = pe_info(_game_exe(game, target))
    plan.update(target=target, bits=bits or 64)
    other = ""
    if with_optiscaler and plan["bits"] == 64:
        # Both usually want the same file name, so OptiScaler loads ReShade
        # itself, from this fixed name.
        plan.update(dll="ReShade64.dll", via=True)
    elif name == "auto":
        plan["dll"] = auto_name(game, imports)
        other = _other_name(game, imports) if plan["dll"] == "dxgi.dll" else ""
    else:
        plan["dll"] = name
    own = _own_files(target)
    for file in (own[n] for n in LOAD_NAMES + _RARE_NAMES if n in own):
        found = describe_reshade(file)
        if found:               # only one can run: the second to start quits
            plan["own"] = f"{found} ({file.name})"
            plan["blocker"] = f"the game already has {plan['own']}"
            return plan
    # Auto steps aside for another mod, but not for an OptiScaler NAGO didn't
    # add: the two only work together when OptiScaler loads ReShade.
    taken = own.get(plan["dll"].casefold())
    theirs = taken is not None and "optiscaler" in opti.file_product(taken).lower()
    if plan["dll"] in own and other and other not in own and not theirs and other != proton_opti:
        plan["dll"] = other
    if plan["dll"].casefold() in own:
        plan["blocker"] = ("the game folder already has "
                           + opti.named_file(own[plan["dll"].casefold()]))
    elif plan["dll"] == proton_opti and not plan["via"]:
        plan["blocker"] = f"Proton's OptiScaler uses {proton_opti}. Set OptiScaler to NAGO"
    return plan


# ── Per-game folder ───────────────────────────────────────────────────────────
def reshade_game_dir(gid) -> Path:
    if not str(gid).isascii() or not str(gid).isdecimal():
        raise ValueError("Invalid ReShade game ID")
    return RESHADE_GAMES / str(gid)


def _win(path) -> str:
    return "Z:" + str(path).replace("/", "\\")


def _ini_value(path) -> str:
    return _win(path).replace(",", ",,")        # a single comma separates list items


def _prepare_game_dir(game: dict, target: Path) -> Path:
    """The game's ReShade folder. Its ReShade.ini is written once, then it is
    the user's: ReShade saves its menu's settings there."""
    folder = reshade_game_dir(game.get("id", ""))
    folder.mkdir(parents=True, exist_ok=True)
    ini, here = folder / "ReShade.ini", _ini_value(target)
    if not ini.is_file():
        effects = _ini_value(EFFECTS_DIR) + "\\**"       # ** = subfolders too
        opti._write_ini(ini, "[GENERAL]\n"
                        f"EffectSearchPaths={effects}\n"
                        f"TextureSearchPaths={effects}\n"
                        "PresetPath=.\\ReShadePreset.ini\n\n"
                        # Add-on mods tell you to put their file next to the exe.
                        f"[ADDON]\nAddonPath={here}\n\n"
                        # NAGO's note of what it set, to tell it from a folder
                        # the user picked. ReShade keeps sections it doesn't know.
                        f"[NAGO]\nAddonPath={here}\n")
        return folder
    text = opti._read_ini(ini)
    addons = opti._ini_get(text, "ADDON", "AddonPath") or ""
    noted = opti._ini_get(text, "NAGO", "AddonPath")
    path = addons.replace(",,", ",")
    old = Path(path[2:].replace("\\", "/")) if path[:2].upper() == "Z:" else None
    install = (game.get("install_dir") or "").strip()
    # The game moved, or starts from another of its folders now. An ini from
    # before the note counts as NAGO's when it points into the game.
    follow = (old is not None and not old.is_dir()) or addons == noted or (
        noted is None and old is not None and bool(install) and old.is_relative_to(install))
    if follow and (addons != here or noted != here):
        text = opti._ini_set(text, "ADDON", "AddonPath", here)
        if noted is None:
            text = text.rstrip("\r\n") + f"\n\n[NAGO]\nAddonPath={here}\n"
        opti._write_ini(ini, opti._ini_set(text, "NAGO", "AddonPath", here))
    return folder


def reshade_forget_game(gid, name: str = "") -> None:
    """The game left the library, to History or for good: its folder goes to the
    Trash, presets included. The owner wants nothing left behind."""
    from .removal import _move_to_trash     # late: removal is a heavy import
    try:
        folder = reshade_game_dir(gid)
        if not folder.is_dir():
            return
        # In the Trash a bare "12" would say nothing.
        named = folder.with_name(f"{slugify(name)}_ReShade_{gid}")
        folder.rename(named)
        if not _move_to_trash(named):
            named.rename(folder)
            _NAGOLog.session(f"[warn] reshade: couldn't move {folder} to the Trash")
    except (OSError, ValueError) as exc:
        _NAGOLog.session(f"[warn] reshade: {gid}'s folder is still there: {exc}")


# ── Into the game folder ──────────────────────────────────────────────────────
def reshade_deploy(game: dict, setting: str, wineprefix: str, opti_gen=None,
                   *, proton_opti: str = "") -> "dict | None":
    """Link ReShade next to the game's exe for this run. `opti_gen`: the run's
    OptiScaler deployment, when there is one. ReShade joins its record.
    `proton_opti`: see reshade_plan.

    Returns {'gen', 'overrides' (DLL names needing n,b), 'env'}, or None when
    nothing was added (the reason is in the launch log). The game's own files
    are never touched."""
    def skip(why):
        _NAGOLog.launch(f"[warn] reshade       {why}")

    edition, _name = parse_setting(setting)
    if not edition:
        return None
    version = get_reshade_version()
    if not version:
        skip("on for this game but not installed — Settings → Tools → ReShade")
        return None
    gid = str(game.get("id", ""))
    steam = game.get("game_type") == "steam"
    with opti._deployment_lock():
        rec = opti._load_state().get(gid)
        joined = bool(rec and opti_gen is not None and rec.get("gen") == opti_gen)
        if rec and not joined and not opti._clear_previous(gid, rec):
            skip("the last run isn't cleaned up yet — skipped")
            return None
        folder = opti.optiscaler_target_dir(game)
        if folder and not steam and not joined and not opti._free_folder(gid, folder):
            skip("another entry is using this game folder — skipped")
            return None
        plan = reshade_plan(game, setting, with_optiscaler=joined, proton_opti=proton_opti)
        target, dll = plan["target"], plan["dll"]
        if target is None:
            skip("game folder not found — skipped")
            return None
        if plan["blocker"]:
            skip(f"not added: {plan['blocker']}.")
            return None
        if joined and str(target) != rec["dir"]:
            skip("OptiScaler is in another folder — skipped")
            return None
        if steam and not joined and not opti._steam_target_free(game, target):
            skip("the game folder isn't certain or is in use — skipped")
            return None
        links = [(_VERSIONS / version / edition / f"ReShade{plan['bits']}.dll", dll)]
        overrides = [] if plan["via"] else [dll[:-4]]
        compiler = _compiler_file(plan["bits"])
        if compiler.is_file() and "d3dcompiler_47.dll" not in _own_files(target):
            links.append((compiler, "d3dcompiler_47.dll"))
        overrides.append("d3dcompiler_47")
        try:
            folder = _prepare_game_dir(game, target)
            if plan["via"] and not _load_through_optiscaler(target, gid):
                skip("LoadReshade is off in this game's OptiScaler.ini — skipped")
                return None
            state = opti._load_state()
            if joined:
                rec = state[gid]
            else:
                rec = opti._new_record(state, game, target, wineprefix)
                rec.update(version=version, method="reshade")
            rec["extras"].append(str(_VERSIONS / version))
            rec["reshade"] = {"dll": dll, "log": str(folder / "ReShade.log"),
                              "started": time.time()}
            # Exact links, journaled before they exist: a crash in between
            # leaves nothing behind that cleanup wouldn't recognise.
            known = rec.setdefault("links", {})
            for src, name in links:
                rec["created"].append(name)
                known[name] = str(src)
            state[gid] = rec
            opti._save_state(state)
            for src, name in links:
                dest = target / name
                if opti._is_ours(dest):
                    dest.unlink()
                os.symlink(src, dest)
        except OSError as exc:
            # Typically a drive that can't hold symlinks (exFAT, FAT32).
            skip(f"couldn't link it into {target} ({exc.strerror or exc}). The game's "
                 "drive may not support links (exFAT/FAT32) — started without ReShade.")
            if joined:
                _take_back(target, gid, links)
            else:
                opti._undeploy_locked(gid)
            return None
        gen = rec["gen"]
    _NAGOLog.launch(f"reshade        {version} ({EDITIONS[edition]}, {plan['bits']}-bit) "
                    + ("through OptiScaler" if plan["via"] else f"as {dll}")
                    + f" in {target}. Home opens its menu. Presets: {folder}")
    return {"gen": gen, "overrides": overrides,
            "env": {"RESHADE_BASE_PATH_OVERRIDE": _win(folder)}}


def _take_back(target: Path, gid: str, links) -> None:
    """ReShade failed halfway into an OptiScaler run: take out its part only.
    Left in, OptiScaler would load it without its settings folder, and it
    would write its files into the game folder."""
    try:
        for src, name in links:
            dest = target / name
            if dest.is_symlink() and os.readlink(dest) == str(src):
                dest.unlink()
        state = opti._load_state()
        rec, tweak = state[gid], ["Plugins", "LoadReshade", "true"]
        rec.pop("reshade", None)
        if tweak in rec["tweaks"]:
            ini = target / "OptiScaler.ini"
            opti._write_ini(ini, opti._revert_tweaks(opti._read_ini(ini), [tweak]))
            rec["tweaks"].remove(tweak)
        opti._save_state(state)
    except OSError as exc:      # cleanup after the game still has the record
        _NAGOLog.launch(f"[warn] reshade       couldn't take it back out ({exc.strerror or exc})")


def _load_through_optiscaler(target: Path, gid: str) -> bool:
    """Turn on OptiScaler's LoadReshade for this run. False when the user set
    it themselves to anything but true."""
    ini = target / "OptiScaler.ini"
    text = opti._read_ini(ini)
    key = ["Plugins", "LoadReshade", "true"]
    text, applied = opti._apply_tweaks(text, [key])
    if applied:
        state = opti._load_state()
        state[gid]["tweaks"] += applied
        opti._save_state(state)         # first, so cleanup always sets it back
        # In place: cleanup knows the file by its inode.
        opti._write_ini(ini, text)
    return (opti._ini_get(text, *key[:2]) or "").lower() == "true"
