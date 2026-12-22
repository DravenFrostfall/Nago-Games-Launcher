"""OptiScaler managed by NAGO: download/update it, and put it next to a game's
exe only while that game runs.

Why NAGO does this itself instead of Proton's PROTON_USE_OPTISCALER: Proton
installs OptiScaler prefix-wide (drive_c/windows/system32/umu), so every
program in the prefix that draws through DirectX loads it, including store
launchers (Rockstar, EA, Ubisoft). OptiScaler's own install method puts it in
the game's exe folder, so only the game loads it. NAGO does exactly that, with
links instead of copies, and takes them out again once the game has closed.

Layout:
  OPTISCALER_HOME/versions/<tag>/   the stable release (shared by all games)
  OPTISCALER_HOME/nightly/<build>/  the nightly build, when that channel is on
  OPTISCALER_HOME/asi-loader/<tag>/ Ultimate ASI Loader (dinput8.dll), for the
                                    OptiScaler.asi load method
  OPTISCALER_HOME/optipatcher/<id>/ OptiPatcher.asi (an OptiScaler plugin)
  OPTISCALER_HOME/deployed.json     what is currently linked into which folder,
                                    ReShade's links included (reshade.py)
  OPTISCALER_GAMES/<game id>/       that game's OptiScaler.ini and last logs
"""
import json
import os
import fcntl
from contextlib import contextmanager
import re
import shutil
import subprocess
import threading
import tempfile
import time
import hashlib
import zipfile
from pathlib import Path

from PyQt6.QtCore import pyqtSignal

from .config import get_setting, merge_save_config, read_config
from .common import OPTISCALER_GAMES, OPTISCALER_HOME, RESHADE_HOME, _requests
from .logs import _NAGOLog
from .threads import _NAGOThread
from .prefix import _norm_prefix_path, iter_wine_prefixes
from .proton_features import script_reads
from .upscalers import OPTISCALER_DLL_NAMES


_OPTISCALER_RELEASES_API = "https://api.github.com/repos/optiscaler/OptiScaler/releases"
# Nightlies moved to their own repo: one pre-release a day (nightly-YYYYMMDD),
# one .7z each, e.g. OptiScaler_v10.0.0-pre1_20261217_ce7aba6e.7z.
_NIGHTLY_RELEASES_API = "https://api.github.com/repos/optiscaler/OptiScaler-nightly/releases"
# Stable releases ship one archive, e.g. Optiscaler_0.9.5-final.20261116.7z
_OPTISCALER_ASSET_RE = re.compile(r"^optiscaler_.+\.7z$", re.IGNORECASE)

# Settings → Tools picks the channel; each keeps one copy in its own folder.
# "versions" is the stable folder's name from before nightlies existed, kept
# so existing installs stay where they are.
_VERSIONS = OPTISCALER_HOME / "versions"
_CHANNELS = {
    "stable":  {"home": _VERSIONS, "key": "optiscaler_version",
                "api": _OPTISCALER_RELEASES_API, "pre": False},
    "nightly": {"home": OPTISCALER_HOME / "nightly", "key": "optiscaler_nightly_version",
                "api": _NIGHTLY_RELEASES_API, "pre": True},
}
_STATE = OPTISCALER_HOME / "deployed.json"
_STATE_LOCK = threading.RLock()

# Shipped in the archive but never put in a game folder: OptiScaler.dll goes
# in under the chosen name, OptiScaler.ini is the game's own copy, the rest
# are licences, readmes and OptiScaler's own install/uninstall scripts.
_NOT_DEPLOYED = {"optiscaler.dll", "optiscaler.ini", "licenses",
                 "setup_linux.sh", "setup_windows.bat", "remove_optiscaler.sh"}
# Files and folders OptiScaler (and its bundled fakenvapi / dlssg_to_fsr3)
# create next to itself while the game runs. Ones NAGO's run created are moved
# into the game's data folder at cleanup, so the last logs stay readable.
_RUNTIME_FILES = ("OptiScaler.log", "fakenvapi.log", "dlssg_to_fsr3.log", "DlssOverrides")

# ── ASI load method + OptiPatcher ─────────────────────────────────────────────
# Some games ignore OptiScaler as dxgi.dll/winmm.dll/...; their wiki pages say
# to load it as OptiScaler.asi through an ASI loader instead. Ultimate ASI
# Loader is one DLL that works under any of these names (x64 builds), and
# loads every *.asi in the game's folder. Bink names are left out: they need
# the game's own bink DLL renamed, which NAGO never does.
ASI_LOADER_NAMES = ["dinput8.dll", "winmm.dll", "version.dll", "dsound.dll",
                    "winhttp.dll", "wininet.dll", "xinput1_3.dll", "xinput1_4.dll",
                    "xinput9_1_0.dll", "dxgi.dll", "d3d11.dll", "d3d12.dll",
                    "d3d9.dll", "d3d10.dll", "xinput1_1.dll", "xinput1_2.dll",
                    "xinputuap.dll"]
# Auto tries every name in order and takes the first one the game folder
# doesn't use. dinput8 first: the name the loader's own docs say usually works.
ASI_AUTO_ORDER = ASI_LOADER_NAMES
# What the Edit dialog's loader dropdown offers: the names that work for most
# games. The rest stay reachable through Auto (and a saved pick still shows).
ASI_MENU_NAMES = ["dinput8.dll", "winmm.dll", "version.dll", "dsound.dll",
                  "winhttp.dll", "xinput1_3.dll"]
_UASI_API = "https://api.github.com/repos/ThirteenAG/Ultimate-ASI-Loader/releases/latest"
_UASI_ASSET = "Ultimate-ASI-Loader_x64.zip"
_PATCHER_API = "https://api.github.com/repos/optiscaler/OptiPatcher/releases/tags/rolling"
_PATCHER_ASSET = "OptiPatcher.asi"
_ASI_HOME = OPTISCALER_HOME / "asi-loader"
_PATCHER_HOME = OPTISCALER_HOME / "optipatcher"
# Not a folder an ASI loader scans, so OptiPatcher never loads twice: 0.9.5
# has no guard against an .asi the loader already ran. NOT OptiScaler's own
# default either, whatever its ini comment says (".\OptiScaler\plugins\"):
# 0.9.5 scans <OptiScaler's folder>\plugins, so _run_tweaks points [Plugins]
# Path here. Without that, OptiPatcher never loaded (RDR2, log had no
# "Loaded: ...OptiPatcher.asi" line).
_PATCHER_SUBDIR = Path("OptiScaler") / "plugins"


def parse_opti_setting(value: str) -> dict:
    """The game's saved OptiScaler choice (the optiscaler_dll column):
    'winmm.dll'                    — OptiScaler under that name
    'asi:auto' / 'asi:dinput8.dll' — OptiScaler.asi + an ASI loader
    either one + '+optipatcher'    — with OptiPatcher
    either one + '+proton'         — Proton's copy, not NAGO's.
    Flags are read in any order. Kept in this one column, not new ones, so
    the database (and the playtime archive's copy of it) needs no change."""
    base, *flags = (value or "").strip().split("+")
    patcher, proton = "optipatcher" in flags, "proton" in flags
    if base.startswith("asi:"):
        return {"method": "asi", "dll": "", "loader": base[4:] or "auto",
                "patcher": patcher, "proton": proton}
    return {"method": "dll" if base else "", "dll": base, "loader": "",
            "patcher": patcher, "proton": proton}


def make_opti_setting(method: str, dll: str = "", loader: str = "auto",
                      patcher: bool = False, proton: bool = False) -> str:
    v = f"asi:{loader or 'auto'}" if method == "asi" else (dll or "")
    if not v:
        return ""
    return v + ("+optipatcher" if patcher else "") + ("+proton" if proton else "")


# ── Installed version ─────────────────────────────────────────────────────────
def optiscaler_channel() -> str:
    return "nightly" if get_setting("optiscaler_channel") == "nightly" else "stable"


def _channel_dir(channel: str) -> "Path | None":
    ch = _CHANNELS[channel]
    tag = (read_config(ch["key"]) or "").strip()
    if not tag:
        return None
    d = ch["home"] / tag
    return d if (d / "OptiScaler.dll").is_file() else None


def optiscaler_installed_dir(channel: "str | None" = None) -> "Path | None":
    """Folder of the copy games use, or None when OptiScaler isn't installed.
    With no channel given: the chosen channel's copy, else the other one's —
    so switching to nightly keeps games on stable until nightly is in."""
    if channel is not None:
        return _channel_dir(channel)
    want = optiscaler_channel()
    other = "stable" if want == "nightly" else "nightly"
    return _channel_dir(want) or _channel_dir(other)


def get_optiscaler_version(channel: "str | None" = None) -> str:
    """Installed build id of a channel (stable 'v0.9.5', nightly
    'v10.0.0-pre1_20261217_ce7aba6e'), or '' when it isn't installed."""
    d = _channel_dir(channel or optiscaler_channel())
    return d.name if d else ""


def optiscaler_version_label(version: str) -> str:
    """Short form for the Settings pill: a nightly's
    'v10.0.0-pre1_20261217_ce7aba6e' reads 'v10.0.0-pre1 · 2026-12-17'."""
    m = re.match(r"^(.+?)_(\d{4})(\d{2})(\d{2})(?:_[0-9a-f]+)?$", version or "")
    return f"{m[1]} · {m[2]}-{m[3]}-{m[4]}" if m else (version or "")


def asi_loader_file() -> "Path | None":
    tag = (read_config("optiscaler_asi_loader") or "").strip()
    f = _ASI_HOME / tag / "dinput8.dll" if tag else None
    return f if f and f.is_file() else None


def optipatcher_file() -> "Path | None":
    tag = (read_config("optiscaler_optipatcher") or "").strip()
    f = _PATCHER_HOME / tag / _PATCHER_ASSET if tag else None
    return f if f and f.is_file() else None


def optiscaler_update_text(current: str, latest: str) -> str:
    """What an OptiScaler update would bring, '' when nothing. The new build
    only: both together don't fit the row (the old one is in its tooltip).
    (The ASI loader and OptiPatcher are separate projects with their own
    Settings rows and update checks.)"""
    if latest and current.lstrip("v") != latest.lstrip("v"):
        return f"→ {optiscaler_version_label(latest)}"
    return ""


def get_asi_loader_version() -> str:
    """Installed Ultimate ASI Loader release ('v9.1.0'), or ''."""
    return (read_config("optiscaler_asi_loader") or "") if asi_loader_file() else ""


def get_optipatcher_version() -> str:
    """Installed OptiPatcher build ('2026-12-10-8b0898b3'), or ''."""
    return (read_config("optiscaler_optipatcher") or "") if optipatcher_file() else ""


# ── Whose OptiScaler a game uses: NAGO's or Proton's ──────────────────────────
# Per game (Edit → Display, the '+proton' flag). NAGO's (default): its copy
# beside the game's exe, game only. Proton's: PROTON_USE_OPTISCALER — the
# Proton build (GE-Proton 11+, Proton-CachyOS) fetches and installs its own
# copy prefix-wide, so store launchers load it too, and only these names exist
# in its package. NAGO also falls back to Proton's when a game is set to NAGO's
# but NAGO's copy isn't installed — nothing is downloaded behind your back.
PROTON_OPTISCALER_NAMES = ("dxgi.dll", "d3d12.dll", "dbghelp.dll", "winmm.dll")
# What NAGO sets to switch Proton's copy on. The launch and the support check
# below both use this, so a build counts as supporting it exactly when it
# reads what NAGO sends — a rename upstream shows as "not supported" instead
# of OptiScaler silently not loading.
PROTON_OPTISCALER_ENV = "PROTON_USE_OPTISCALER"


def proton_supports_optiscaler(proton: str) -> "bool | None":
    """GE-Proton 11+ and Proton-CachyOS do, Valve's doesn't. None when it
    can't tell — no warning then (see proton_features)."""
    return script_reads(proton, PROTON_OPTISCALER_ENV)


def optiscaler_route(setting: str = "", *, system_wine: bool = False) -> "tuple[str, str]":
    """Return the effective source and an explanation for any fallback or skip."""
    proton = parse_opti_setting(setting)["proton"]
    if not proton and optiscaler_installed_dir() is not None:
        return "nago", ""
    if system_wine:
        if proton:
            return "off", "System Wine can't load Proton's OptiScaler. Choose NAGO to use it with Wine."
        return "off", "Install NAGO's OptiScaler in Settings → Tools to use it with System Wine."
    return "proton", "" if proton else "NAGO's OptiScaler isn't installed"


def proton_optiscaler_name(env: dict) -> str:
    """The file name Proton's own OptiScaler takes with this env, '' when off."""
    if (env.get(PROTON_OPTISCALER_ENV) or "").strip().lower() in ("", "0", "false", "no", "off"):
        return ""
    return (env.get("PROTON_OPTISCALER_NAME") or "dxgi.dll").strip().lower()


def proton_optiscaler_pick(setting: str) -> str:
    """The name NAGO asks Proton for. Its package knows only a few."""
    opt = parse_opti_setting(setting)
    return (opt["dll"] if opt["method"] == "dll" and opt["dll"] in PROTON_OPTISCALER_NAMES
            else "dxgi.dll")


def _game_data_dir(gid) -> Path:
    if not str(gid).isascii() or not str(gid).isdecimal():
        raise ValueError("Invalid OptiScaler game ID")
    return OPTISCALER_GAMES / str(gid)


# ── Prefix activity ───────────────────────────────────────────────────────────
def _prefix_busy(wineprefix: str) -> int:
    """How many processes run in this Wine prefix. Matches WINEPREFIX the way
    the kill code does (_norm_prefix_path): Proton runs Wine with
    WINEPREFIX=<prefix>/pfx while NAGO starts umu with <prefix>, and
    <prefix>/pfx -> . — so both spellings, and any symlinked route, count."""
    want = _norm_prefix_path(wineprefix) if wineprefix else ""
    if not want:
        return 0
    try:
        return sum(path == want for _, path in iter_wine_prefixes())
    except OSError:
        return 0


# ── Per-run ini tweaks ────────────────────────────────────────────────────────
def _ini_get(text: str, section: str, key: str) -> "str | None":
    cur = None
    for line in text.splitlines():
        t = line.strip()
        if t.startswith("[") and t.endswith("]"):
            cur = t[1:-1].strip().lower()
        elif cur == section.lower() and "=" in t and not t.startswith(";"):
            k, v = t.split("=", 1)
            if k.strip().lower() == key.lower():
                return v.strip()
    return None


def _ini_set(text: str, section: str, key: str, value: str) -> str:
    """Set an existing key in a section, keeping the file's line endings."""
    out, cur = [], None
    for line in text.splitlines(keepends=True):
        t = line.strip()
        if t.startswith("[") and t.endswith("]"):
            cur = t[1:-1].strip().lower()
        elif cur == section.lower() and "=" in t and not t.startswith(";"):
            k = t.split("=", 1)[0]
            if k.strip().lower() == key.lower():
                eol = line[len(line.rstrip("\r\n")):]
                line = f"{k.strip()}={value}{eol}"
        out.append(line)
    return "".join(out)


def _run_tweaks(gid, patcher_dir: "Path | None") -> list:
    """Ini values NAGO sets for one run, each only where the game's ini leaves
    it on auto: [section, key, value].
    - A log file (Info level — the default, Trace, is heavy) written straight
      into NAGO's per-game folder, whatever folder the game runs from. That
      log is how NAGO tells whether OptiScaler actually loaded.
    - With OptiPatcher: let OptiScaler load the *.asi in patcher_dir, given
      as an absolute path (its default is a different folder)."""
    log = _game_data_dir(gid) / "OptiScaler.log"
    out = [["Log", "LogToFile", "true"], ["Log", "LogLevel", "2"],
           ["Log", "LogFileName", "Z:" + str(log).replace("/", "\\")]]
    if patcher_dir is not None:
        out.append(["Plugins", "LoadAsiPlugins", "true"])
        out.append(["Plugins", "Path", "Z:" + str(patcher_dir).replace("/", "\\")])
    return out


def _apply_tweaks(ini_text: str, tweaks: list) -> "tuple[str, list]":
    applied = []
    for sec, k, v in tweaks:
        if (_ini_get(ini_text, sec, k) or "").lower() == "auto":
            ini_text = _ini_set(ini_text, sec, k, v)
            applied.append([sec, k, v])
    return ini_text, applied


def _revert_tweaks(ini_text: str, applied: list) -> str:
    """Put NAGO's run-only values back to auto before the ini is saved as the
    game's own — unless the user changed them in the overlay meanwhile."""
    for sec, k, v in applied:
        if (_ini_get(ini_text, sec, k) or "") == v:
            ini_text = _ini_set(ini_text, sec, k, "auto")
    return ini_text


def _read_ini(p: Path) -> str:
    return p.read_bytes().decode("utf-8", "surrogateescape")


def _write_ini(p: Path, text: str) -> None:
    p.write_bytes(text.encode("utf-8", "surrogateescape"))


# ── Download / update ─────────────────────────────────────────────────────────
def _latest_release(channel: str = "stable") -> "tuple[str, str, str]":
    """(build id, download url, digest) of the channel's newest build with a
    .7z. Stable: the release tag ('v0.9.5'), pre-releases skipped. Nightly:
    every release is a pre-release, and one tag a day says too little, so the
    id is the archive's name ('v10.0.0-pre1_20261217_ce7aba6e'). Newest by
    publish date, not by name or list order."""
    ch = _CHANNELS[channel]
    r = _requests().get(ch["api"], headers={"Accept": "application/vnd.github+json"},
                        params={"per_page": 15}, timeout=15)
    r.raise_for_status()
    rels = [rel for rel in (r.json() or [])
            if not rel.get("draft") and (ch["pre"] or not rel.get("prerelease"))]
    rels.sort(key=lambda rel: rel.get("published_at") or "", reverse=True)
    for rel in rels:
        for a in rel.get("assets", []):
            name = a.get("name", "")
            if _OPTISCALER_ASSET_RE.match(name):
                tag = (re.sub(r"(?i)^optiscaler_|\.7z$", "", name) if channel == "nightly"
                       else rel.get("tag_name", "")) or "unknown"
                return tag, a.get("browser_download_url", ""), a.get("digest", "") or ""
    return "", "", ""


def _gh_asset(api: str, asset: str) -> "tuple[str, str, str]":
    """(version id, url, digest) of one named asset of a GitHub release.
    OptiPatcher only has a rolling tag, so its id is built from the upload
    date and checksum, which change with every new build."""
    r = _requests().get(api, headers={"Accept": "application/vnd.github+json"}, timeout=20)
    r.raise_for_status()
    rel = r.json() or {}
    for a in rel.get("assets", []):
        if a.get("name", "") == asset:
            digest = a.get("digest", "") or ""
            tag = rel.get("tag_name", "") or "unknown"
            if tag == "rolling":
                tag = (a.get("updated_at", "") or "")[:10] + (
                    "-" + digest.split(":", 1)[-1][:8] if digest else "")
            return tag, a.get("browser_download_url", ""), digest
    return "", "", ""


def _download(url: str, dest: Path, progress=None, label="") -> None:
    with _requests().get(url, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done = 0
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                if total and progress:
                    progress(f"{label}… {(done * 100) // total}%")


def _install_extra(kind: str, progress) -> str:
    """Bring the ASI loader ('asi') or OptiPatcher ('patcher') up to date.
    Returns '' on success, else what went wrong."""
    if kind == "asi":
        api, asset, home, key, label = _UASI_API, _UASI_ASSET, _ASI_HOME, "optiscaler_asi_loader", "Ultimate ASI Loader"
        have = asi_loader_file()
    else:
        api, asset, home, key, label = _PATCHER_API, _PATCHER_ASSET, _PATCHER_HOME, "optiscaler_optipatcher", "OptiPatcher"
        have = optipatcher_file()
    tmp = home / "download.tmp"
    try:
        tag, url, digest = _gh_asset(api, asset)
        if not url:
            return f"{label}: no {asset} in its latest release."
        if have is not None and have.parent.name == tag:
            return ""
        home.mkdir(parents=True, exist_ok=True)
        progress(f"Downloading {label}…")
        _download(url, tmp, progress, f"Downloading {label}")
        _verify_digest(tmp, digest)
        final = home / tag
        shutil.rmtree(final, ignore_errors=True)
        final.mkdir(parents=True)
        if kind == "asi":
            with zipfile.ZipFile(tmp) as z:
                names = [n for n in z.namelist() if n.lower().endswith(".dll")]
                if not names:
                    raise RuntimeError("the zip has no DLL in it")
                (final / "dinput8.dll").write_bytes(z.read(names[0]))
        else:
            shutil.move(str(tmp), str(final / asset))
        merge_save_config({key: tag})
        # Old copies go unless a running game still links to them.
        in_use = set()
        with _STATE_LOCK:
            for rec in _load_state().values():
                if isinstance(rec, dict):
                    in_use.update(rec.get("extras", []))
        for d in home.iterdir():
            if d.is_dir() and d.name != tag and str(d) not in in_use:
                shutil.rmtree(d, ignore_errors=True)
        return ""
    except Exception as e:
        return f"{label}: {e}"
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _extract_7z(archive: Path, dest: Path) -> None:
    """Unpack a .7z with 7-Zip or bsdtar. OptiScaler's archives use the BCJ2
    filter, which neither Python nor the py7zr module can decode."""
    dest.mkdir(parents=True, exist_ok=True)
    for tool, args in (("7z",  ["x", "-y", f"-o{dest}", str(archive)]),
                       ("7zz", ["x", "-y", f"-o{dest}", str(archive)]),
                       ("7za", ["x", "-y", f"-o{dest}", str(archive)]),
                       ("bsdtar", ["-xf", str(archive), "-C", str(dest)])):
        exe = shutil.which(tool)
        if not exe:
            continue
        res = subprocess.run([exe, *args], capture_output=True, text=True, timeout=600)
        if res.returncode == 0:
            return
        raise RuntimeError(f"{tool} couldn't unpack the archive:\n"
                           f"{(res.stderr or res.stdout).strip()[-400:]}")
    raise RuntimeError(
        "OptiScaler comes as a .7z archive, and nothing on this system can "
        "unpack it.\n\nInstall 7-Zip, then press Install again:\n"
        "  Fedora:  sudo dnf install 7zip\n"
        "  Arch:    sudo pacman -S 7zip")


def _verify_digest(path: Path, digest: str) -> None:
    if not digest or ":" not in digest:
        return
    algo, expected = digest.split(":", 1)
    algo, expected = algo.lower(), expected.strip().lower()
    if algo not in ("sha256", "sha512", "sha1") or not expected:
        return
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != expected:
        raise RuntimeError("Checksum mismatch — the download may be corrupted.\n"
                           f"Expected ({algo}): {expected[:32]}…\n"
                           f"Actual:   {h.hexdigest()[:32]}…")


def _prune_old_versions(keep: str, home: Path = _VERSIONS) -> None:
    """Delete a channel's older builds, except one a running game still links
    to (it goes after a later update, once that game has closed)."""
    in_use = {keep}
    with _STATE_LOCK:
        for rec in _load_state().values():
            if isinstance(rec, dict):
                in_use.add(rec.get("version", ""))
    try:
        for d in home.iterdir():
            if d.is_dir() and d.name not in in_use:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


class OptiScalerInstallWorker(_NAGOThread):
    """Downloads a channel's newest OptiScaler build into that channel's own
    folder, replacing the one there."""
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def __init__(self, channel: str = "stable", parent=None):
        super().__init__(parent)
        self.channel = channel if channel in _CHANNELS else "stable"

    def run(self):
        ch = _CHANNELS[self.channel]
        home = ch["home"]
        tmp = OPTISCALER_HOME / f"download-{self.channel}.7z.tmp"
        work = None
        try:
            self.progress.emit("Checking…")
            tag, url, digest = _latest_release(self.channel)
            if not url:
                self.failed.emit(f"No OptiScaler {self.channel} build with a .7z archive "
                                 "was found.\n\nThe upstream asset naming may have changed.")
                return
            if get_optiscaler_version(self.channel) == tag:
                self.finished_ok.emit(tag)
                return
            OPTISCALER_HOME.mkdir(parents=True, exist_ok=True)
            self.progress.emit("Downloading…")
            with _requests().get(url, stream=True, timeout=300) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                done = 0
                with open(tmp, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            self.progress.emit(f"Downloading {(done * 100) // total}%")
            self.progress.emit("Verifying…")
            _verify_digest(tmp, digest)
            self.progress.emit("Unpacking…")
            work = home / f".unpack-{tag}"
            home.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(work, ignore_errors=True)
            _extract_7z(tmp, work)
            root = work
            if not (root / "OptiScaler.dll").is_file():
                # Tolerate a release that wraps everything in one folder.
                subs = [p for p in root.iterdir() if p.is_dir()]
                hit = [p for p in subs if (p / "OptiScaler.dll").is_file()]
                if not hit:
                    raise RuntimeError("The archive has no OptiScaler.dll — "
                                       "the release layout may have changed.")
                root = hit[0]
            final = home / tag
            shutil.rmtree(final, ignore_errors=True)
            root.rename(final)
            shutil.rmtree(work, ignore_errors=True)
            work = None
            tmp.unlink(missing_ok=True)
            merge_save_config({ch["key"]: tag})
            _prune_old_versions(tag, home)
            self.finished_ok.emit(tag)
        except Exception as e:
            self.failed.emit(str(e))
        finally:
            try:
                tmp.unlink(missing_ok=True)
                if work is not None:
                    shutil.rmtree(work, ignore_errors=True)
            except Exception:
                pass


class OptiScalerLatestVersionWorker(_NAGOThread):
    """A channel's newest OptiScaler build id, or '' when the check failed."""
    got_version = pyqtSignal(str)

    def __init__(self, channel: str = "stable", parent=None):
        super().__init__(parent)
        self.channel = channel if channel in _CHANNELS else "stable"

    def run(self):
        try:
            self.got_version.emit(_latest_release(self.channel)[0] or "")
        except Exception:
            self.got_version.emit("")


class ASILoaderInstallWorker(_NAGOThread):
    """Downloads the newest Ultimate ASI Loader (its own Settings row; a
    separate project from OptiScaler, needed only for ASI mode)."""
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def run(self):
        err = _install_extra("asi", self.progress.emit)
        if err:
            self.failed.emit(err)
        else:
            self.finished_ok.emit(get_asi_loader_version())


class ASILoaderLatestVersionWorker(_NAGOThread):
    """Newest Ultimate ASI Loader release tag, '' when the check failed."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            self.got_version.emit(_gh_asset(_UASI_API, _UASI_ASSET)[0])
        except Exception:
            self.got_version.emit("")


class OptiPatcherInstallWorker(_NAGOThread):
    """Downloads the newest OptiPatcher build (its own Settings row)."""
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def run(self):
        err = _install_extra("patcher", self.progress.emit)
        if err:
            self.failed.emit(err)
        else:
            self.finished_ok.emit(get_optipatcher_version())


class OptiPatcherLatestVersionWorker(_NAGOThread):
    """Newest OptiPatcher build id, '' when the check failed."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            self.got_version.emit(_gh_asset(_PATCHER_API, _PATCHER_ASSET)[0])
        except Exception:
            self.got_version.emit("")


# ── Where OptiScaler goes for a game ──────────────────────────────────────────
def optiscaler_target_dir(game: dict) -> "Path | None":
    """The folder of the exe that actually runs: the entry's exe folder, or for
    an Unreal Engine game started through a small exe at its root, the
    <Game>/Binaries/Win64 folder holding the real *-Shipping.exe."""
    exe = (game.get("exe_path") or "").strip()
    if not exe:
        return None
    d = Path(exe).parent
    if not d.is_dir():
        return None
    if exe.lower().endswith("-shipping.exe") or not (d / "Engine").is_dir():
        return d
    try:
        for sub in sorted(d.iterdir()):
            win64 = sub / "Binaries" / "Win64"
            if sub.name != "Engine" and win64.is_dir() and any(
                    p.name.lower().endswith("-shipping.exe") for p in win64.iterdir()):
                return win64
    except OSError:
        pass
    return d


def _is_ours(path: Path) -> bool:
    """A link NAGO made, pointing into its OptiScaler or ReShade folder."""
    try:
        return path.is_symlink() and os.readlink(path).startswith(
            (str(OPTISCALER_HOME) + os.sep, str(RESHADE_HOME) + os.sep))
    except OSError:
        return False


def _looks_like_asi_loader(p: Path) -> bool:
    """An ASI loader has to look for '*.asi' files, so the text '.asi' is in
    it (ASCII or UTF-16). Other mods that use the same DLL names — ReShade,
    trainers, fixes — normally don't carry it. A strong hint, not proof."""
    try:
        with open(p, "rb") as f:
            data = f.read(64 << 20).lower()
    except OSError:
        return False
    return b".asi" in data or b".\x00a\x00s\x00i\x00" in data


def _own_file(p: Path) -> "Path | None":
    """The game's own file (or another mod's) under this name, spelled as it
    is on disk, not a NAGO link. Wine ignores upper and lower case: a DXGI.dll
    in the folder is the game's dxgi.dll."""
    if os.path.lexists(p) and not _is_ours(p):
        return p
    try:
        return next((q for q in p.parent.iterdir()
                     if q.name.casefold() == p.name.casefold() and not _is_ours(q)), None)
    except OSError:
        return None


def _taken(p: Path) -> bool:
    return _own_file(p) is not None


def read_program(p: Path) -> bytes:
    try:
        with open(p, "rb") as f:
            return f.read(64 << 20)
    except OSError:
        return b""


def version_text(data: bytes, name: str) -> str:
    """One entry ("ProductName") of a Windows file's version info, or ''."""
    key = (name + "\0").encode("utf-16-le")
    at = data.rfind(key)
    if at < 0:
        return ""
    raw = data[at + len(key):at + len(key) + 200]
    return raw[:len(raw) & ~1].decode("utf-16-le", "ignore").lstrip("\0").split("\0")[0].strip()


def file_product(p: Path) -> str:
    """What a Windows file calls itself in its version info ("ReShade", "DXVK",
    "OptiScaler", "Ultimate-ASI-Loader"), or ''."""
    text = version_text(read_program(p), "ProductName")
    # Longer ones ("Microsoft® Windows® Operating System") say nothing useful
    # and don't fit Edit Game's warning row.
    return text if len(text) <= 20 and text.isprintable() else ""


def named_file(p: Path) -> str:
    """'dxgi.dll (DXVK)', or just the name when the file doesn't say."""
    product = file_product(p)
    return f"{p.name} ({product})" if product else p.name


def optiscaler_plan(game: dict, setting: str) -> dict:
    """What a launch would put in the game folder, without touching it.
    {'target', 'dll' (name OptiScaler goes in as), 'loader' (ASI loader name,
    '' for the DLL method), 'own_loader' (True: the game already has an ASI
    loader under that name, NAGO adds none), 'blocker' (why it can't go in,
    or ''), 'info' (one line for the Edit dialog)}."""
    opt = parse_opti_setting(setting)
    plan = {"target": None, "dll": "", "loader": "", "own_loader": False,
            "blocker": "", "info": "", "patcher": opt["patcher"]}
    d = optiscaler_target_dir(game)
    plan["target"] = d
    if opt["method"] == "asi":
        plan["dll"] = "OptiScaler.asi"
    else:
        plan["dll"] = opt["dll"]
    if d is None:
        return plan
    gid = str(game.get("id", ""))
    if _taken(d / "OptiScaler.ini") and gid not in _load_state():
        plan["blocker"] = "The game folder already has its own OptiScaler install"
        return plan
    if opt["method"] != "asi":
        if plan["dll"] and _taken(d / plan["dll"]):
            plan["blocker"] = f"The game folder already has its own {named_file(_own_file(d / plan['dll']))}"
        return plan
    if _taken(d / "OptiScaler.asi"):
        plan["blocker"] = "The game folder already has its own OptiScaler.asi"
        return plan
    want = opt["loader"]
    if want == "auto":
        for n in ASI_LOADER_NAMES:
            if _taken(d / n) and _looks_like_asi_loader(_own_file(d / n)):
                plan.update(loader=n, own_loader=True,
                            info=f"{n} in the game folder looks like an ASI loader — "
                                 "OptiScaler.asi will load through it.")
                return plan
        busy = [n for n in ASI_AUTO_ORDER if _taken(d / n)]
        for n in ASI_AUTO_ORDER:
            if n not in busy:
                plan["loader"] = n
                plan["info"] = (f"NAGO's ASI loader goes in as {n}"
                                + (f" ({', '.join(busy)} taken by other mods)." if busy else "."))
                return plan
        plan["blocker"] = ("Every ASI loader name is taken by other mods — "
                           "pick a DLL name instead of an ASI loader")
        return plan
    if want not in ASI_LOADER_NAMES:
        plan["blocker"] = f"Unknown ASI loader name {want!r}"
        return plan
    plan["loader"] = want
    if _taken(d / want):
        if _looks_like_asi_loader(_own_file(d / want)):
            plan["own_loader"] = True
            plan["info"] = (f"{want} in the game folder looks like an ASI loader — "
                            "OptiScaler.asi will load through it.")
        else:
            plan["blocker"] = (f"The game folder already has its own {named_file(_own_file(d / want))}, "
                               "and it isn't an ASI loader")
    else:
        plan["info"] = f"NAGO's ASI loader goes in as {want}."
    return plan


def optiscaler_blocker(game: dict, setting: str) -> str:
    """Why OptiScaler can't go into this game's folder with this setting, or ''."""
    return optiscaler_plan(game, setting)["blocker"]


# ── Deployment record ─────────────────────────────────────────────────────────
@contextmanager
def _deployment_lock():
    """Serialize journal writes between the GUI and independent Steam wrappers."""
    with _STATE_LOCK:
        OPTISCALER_HOME.mkdir(parents=True, exist_ok=True)
        with (_STATE.parent / ".deployment.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _pid_start(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _steam_active(rec):
    pid = rec.get("steam_pid")
    if not pid or not Path(f"/proc/{pid}").exists():
        return False
    start = _pid_start(pid)
    return not start or not rec.get("pid_start") or rec["pid_start"] == start


def steam_activity(prefix):
    """Distinguish a live game from persistent store clients and Wine services.
    Unknown processes count as busy. Only used after Steam's command exits."""
    from .programs import is_helper, windows_image
    want = _norm_prefix_path(prefix)
    status = "idle"
    try:
        for proc, path in iter_wine_prefixes():
            if path != want:
                continue
            try:
                cmd = (proc / "cmdline").read_bytes()
            except FileNotFoundError:
                continue
            image = windows_image(cmd)
            if not image:
                # windows_image omits Wine's own services. They may also
                # appear as the argument following the Wine executable.
                args = cmd.split(b"\0", 2)
                image = args[0].decode(errors="replace")
                if Path(image).name in ("wine", "wine64", "wine-preloader", "wine64-preloader") and len(args) > 1:
                    image = args[1].decode(errors="replace").strip('"')
            name = image.replace("\\", "/").rsplit("/", 1)[-1].lower()
            if is_helper(image) or name in {"launcher.exe", "wineserver", "wineserver64", "rpcss.exe",
                                             "svchost.exe", "plugplay.exe", "conhost.exe"}:
                status = "helpers"
            else:
                return "busy"
    except OSError:
        return "busy"
    return status


def _directory_matches(d, rec):
    try:
        if not d.is_dir():
            return False
        if not rec.get("steam_pid"):
            return True
        return (not d.is_symlink() and d.resolve() == d
                and ("dir_inode" not in rec or d.stat().st_ino == rec["dir_inode"]))
    except OSError:
        return False


def _case_conflict(folder, name):
    return folder.is_dir() and any(p.name != name and p.name.casefold() == name.casefold()
                                   for p in folder.iterdir())


def _load_state() -> dict:
    try:
        return json.loads(_STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    OPTISCALER_HOME.mkdir(parents=True, exist_ok=True)
    tmp = _STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(_STATE)


def _clear_previous(gid: str, previous: dict) -> bool:
    """Take out what an earlier run left. False while that run is still going,
    or when its files can't be reached: its record must stay as it is."""
    if _steam_active(previous) or (previous.get("steam_pid") and
                                   steam_activity(previous.get("pfx", "")) != "idle"):
        return False
    _undeploy_locked(gid)
    return gid not in _load_state()


def _free_folder(gid: str, target: Path) -> bool:
    """Take out what another entry's run left in this folder. False while that
    run is still going. Its cleanup would otherwise remove this run's links,
    which have the same names and point at the same files."""
    for other, rec in list(_load_state().items()):
        if other == gid or not isinstance(rec, dict) or rec.get("dir") != str(target):
            continue
        if not rec.get("steam_pid") and _prefix_busy(rec.get("pfx", "")):
            return False
        if not _clear_previous(other, rec):
            return False
    return True


def _steam_target_free(game: dict, target: Path) -> bool:
    """Only the wrapper supplies this resolved, manifest-checked folder."""
    return target == game.get("_steam_target") and not any(
        r.get("dir") == str(target) for r in _load_state().values() if isinstance(r, dict))


def _new_record(state: dict, game: dict, target: Path, wineprefix: str) -> dict:
    """What cleanup needs to know about this run, before anything is linked."""
    gen = state["_gen"] = int(state.get("_gen", 0)) + 1
    rec = {"dir": str(target), "created": [], "dirs": [], "ini": False,
           "pfx": wineprefix, "gen": gen,
           "pre_runtime": [n for n in _RUNTIME_FILES if os.path.lexists(target / n)],
           "started": time.time(), "tweaks": [], "extras": []}
    if game.get("game_type") == "steam":
        rec.update(steam_pid=os.getpid(), pid_start=_pid_start(os.getpid()),
                   dir_inode=target.stat().st_ino, links={}, appid=game.get("_steam_appid"))
    return rec


def optiscaler_deploy(game: dict, setting: str, wineprefix: str) -> "dict | None":
    """Link OptiScaler into the game's exe folder for this run.

    Returns {'gen': n, 'overrides': [dll names needing n,b]} to hand to the
    launch, or None when nothing was deployed (the reason is in the launch
    log). Files the game folder already has are never touched: a game's own
    copy of e.g. libxess.dll stays and is used instead of OptiScaler's."""
    gid = str(game.get("id", ""))
    opt = parse_opti_setting(setting)
    src = optiscaler_installed_dir()
    if src is None:
        _NAGOLog.launch("[warn] optiscaler    on for this game but not installed — "
                        "Settings → Tools → OptiScaler")
        return None
    if opt["method"] == "dll" and opt["dll"] not in OPTISCALER_DLL_NAMES:
        _NAGOLog.launch(f"[warn] optiscaler    unknown file name {opt['dll']!r} — skipped")
        return None
    loader_src = asi_loader_file()
    patcher_src = optipatcher_file() if opt["patcher"] else None
    if opt["patcher"] and patcher_src is None:
        _NAGOLog.launch("[warn] optiscaler    OptiPatcher is on but not installed — "
                        "Settings → Tools → OptiScaler, press update")
    with _deployment_lock():
        previous = _load_state().get(gid)
        if previous and not _clear_previous(gid, previous):
            return None
        folder = optiscaler_target_dir(game)
        if folder and game.get("game_type") != "steam" and not _free_folder(gid, folder):
            _NAGOLog.launch("[warn] optiscaler    another entry is using this game folder — skipped")
            return None
        plan = optiscaler_plan(game, setting)
        target = plan["target"]
        if target is None:
            _NAGOLog.launch("[warn] optiscaler    game folder not found — skipped")
            return None
        if plan["blocker"]:
            _NAGOLog.launch(f"[warn] optiscaler    {plan['blocker']} — OptiScaler not added. "
                            "Pick another file name in Edit → Display, or remove that file.")
            return None
        if opt["method"] == "asi" and not plan["own_loader"] and loader_src is None:
            _NAGOLog.launch("[warn] optiscaler    the ASI loader isn't installed — "
                            "Settings → Tools → OptiScaler, press update")
            return None
        steam = game.get("game_type") == "steam"
        if steam:
            if not _steam_target_free(game, target):
                return None
            # Wine treats names case-insensitively. Refuse dangling links too.
            reserved = {"optiscaler.ini", plan["dll"].lower()}
            if plan["loader"] and not plan["own_loader"]:
                reserved.add(plan["loader"].lower())
            if any(p.name.lower() in reserved or _is_ours(p) for p in target.iterdir()):
                return None
            if plan["loader"] and _case_conflict(target, plan["loader"]):
                return None
            if patcher_src:
                folder = target
                for part in _PATCHER_SUBDIR.parts:
                    if _case_conflict(folder, part):
                        return None
                    folder /= part
                    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                        return None
                if folder.exists() and any(p.name.lower() == _PATCHER_ASSET.lower() for p in folder.iterdir()):
                    return None
        state = _load_state()
        rec = _new_record(state, game, target, wineprefix)
        rec.update(version=src.name, method=opt["method"])
        gen = rec["gen"]
        state[gid] = rec
        _save_state(state)          # written first, so a crash mid-way is still cleaned up
        kept = []
        failed = None

        def _link(src_path: Path, rel: str):
            dest = target / rel
            if not steam and _is_ours(dest):
                dest.unlink()
            # Journal the exact destination before exposure. A killed wrapper
            # never reaches the final save. Recovery checks the link target.
            rec["created"].append(rel)
            if steam:
                rec["links"][rel] = str(src_path)
                _save_state(state)
            os.symlink(src_path, dest)
        try:
            for entry in sorted(src.iterdir()):
                low = entry.name.lower()
                if low in _NOT_DEPLOYED or low.startswith("!!"):
                    continue
                dest = target / entry.name
                if _taken(dest) or (steam and _case_conflict(target, entry.name)):
                    kept.append(entry.name)
                    continue
                _link(entry, entry.name)
            _link(src / "OptiScaler.dll", plan["dll"])
            if opt["method"] == "asi" and not plan["own_loader"]:
                _link(loader_src, plan["loader"])
                rec["extras"].append(str(loader_src.parent))
            if patcher_src is not None:
                # Make only the folders that are missing, and remember them.
                cur = target
                for part in _PATCHER_SUBDIR.parts:
                    cur = cur / part
                    if cur.is_symlink():
                        raise OSError("Unsafe plugin directory")
                    if not cur.exists():
                        cur.mkdir()
                        rec["dirs"].append(str(cur.relative_to(target)))
                rel = str(_PATCHER_SUBDIR / _PATCHER_ASSET)
                if _taken(target / rel):
                    kept.append(rel)
                else:
                    _link(patcher_src, rel)
                    rec["extras"].append(str(patcher_src.parent))
            ini = _game_data_dir(gid) / "OptiScaler.ini"
            if not ini.is_file():
                ini.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src / "OptiScaler.ini", ini)
            text, rec["tweaks"] = _apply_tweaks(
                _read_ini(ini), _run_tweaks(
                    gid, target / _PATCHER_SUBDIR if patcher_src is not None else None))
            if not steam:
                with (target / "OptiScaler.ini").open("xb") as stream:
                    stat = os.fstat(stream.fileno())
                    rec["ini_identity"] = [stat.st_dev, stat.st_ino]
                    rec["ini"] = True
                    stream.write(text.encode("utf-8", "surrogateescape"))
            else:
                # Publish the INI only after its identity is durable. A file
                # created by the user meanwhile must never be replaced.
                from .prefix_install import _move
                with tempfile.NamedTemporaryFile(dir=target, prefix=".nago-ini-", delete=False) as tmp:
                    rec["staging"] = tmp.name
                    stat = os.fstat(tmp.fileno())
                    rec["ini_identity"] = [stat.st_dev, stat.st_ino]
                    tmp.write(text.encode("utf-8", "surrogateescape"))
                rec["ini"] = True
                _save_state(state)
                _move(Path(tmp.name), target / "OptiScaler.ini")
                rec.pop("staging")
        except OSError as e:
            # Typically a drive that can't hold symlinks (exFAT, FAT32).
            failed = e
        finally:
            state = _load_state()
            state[gid] = rec
            _save_state(state)
        if failed is not None:
            _undeploy_locked(gid)   # takes back whatever was linked before the failure
            _NAGOLog.launch(f"[warn] optiscaler    couldn't link it into {target} ({failed.strerror or failed}). "
                            "The game's drive may not support links (exFAT/FAT32) — "
                            "game started without OptiScaler.")
            return None
    how = (f"as OptiScaler.asi via {'the game’s own' if plan['own_loader'] else 'NAGO’s'} "
           f"ASI loader ({plan['loader']})" if opt["method"] == "asi" else f"as {plan['dll']}")
    used = "nightly" if src.parent == _CHANNELS["nightly"]["home"] else "stable"
    if used != optiscaler_channel():
        _NAGOLog.launch(f"[warn] optiscaler    {optiscaler_channel()} isn't downloaded yet — "
                        f"using {used} (Settings → Tools → OptiScaler)")
    _NAGOLog.launch(f"optiscaler     {src.name} ({used}) {how}"
                    + (" + OptiPatcher" if patcher_src is not None and
                       str(_PATCHER_SUBDIR / _PATCHER_ASSET) in rec["created"] else "")
                    + f" in {target}"
                    + (f" (game's own kept: {', '.join(kept)})" if kept else ""))
    overrides = [plan["loader"] if opt["method"] == "asi" else plan["dll"]]
    return {"gen": gen, "overrides": [n[:-4] for n in overrides if n.lower().endswith(".dll")]}


def _undeploy(gid: str, *, generation=None, wrapper=False) -> None:
    with _deployment_lock():
        rec = _load_state().get(gid)
        if not rec or (generation is not None and rec.get("gen") != generation):
            return
        if rec.get("steam_pid"):
            if _steam_active(rec) and not (wrapper and rec["steam_pid"] == os.getpid()):
                return
            if steam_activity(rec.get("pfx", "")) == "busy":
                return
        _undeploy_locked(gid)


def _undeploy_locked(gid: str) -> None:
    """Take a game's OptiScaler back out of its folder. Saves the game's
    OptiScaler.ini (OptiScaler writes overlay changes there) and moves the
    run's logs into OPTISCALER_GAMES/<id>/."""
    with _STATE_LOCK:
        state = _load_state()
        rec = state.get(gid)
        if not rec:
            return
        d = Path(rec.get("dir", ""))
        if not _directory_matches(d, rec):
            return
        retry = False
        for name in rec.get("created", []):
            p = d / name
            try:
                if rec.get("steam_pid") and p.parent.resolve() != p.parent:
                    retry = True
                    continue
                expected = rec.get("links", {}).get(name)
                if expected:
                    if p.is_symlink() and os.readlink(p) == expected:
                        p.unlink()
                elif _is_ours(p):
                    p.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                retry = True
        if rec.get("staging"):
            tmp = Path(rec["staging"])
            try:
                if tmp.parent == d and tmp.name.startswith(".nago-ini-") and tmp.exists():
                    st = tmp.lstat()
                    if [st.st_dev, st.st_ino] == rec.get("ini_identity"):
                        tmp.unlink()
            except OSError:
                retry = True
        data = _game_data_dir(gid)
        if rec.get("ini"):
            ini = d / "OptiScaler.ini"
            try:
                identity = rec.get("ini_identity")
                if (ini.is_file() and not ini.is_symlink() and
                        (not identity or [ini.stat().st_dev, ini.stat().st_ino] == identity)):
                    data.mkdir(parents=True, exist_ok=True)
                    if ini.stat().st_size > 0:
                        tw = rec.get("tweaks") or [["Log", k, v] for k, v in
                                                   (rec.get("log_tweaks") or {}).items()]
                        _write_ini(data / "OptiScaler.ini", _revert_tweaks(_read_ini(ini), tw))
                    ini.unlink()
            except OSError:
                retry = True
        for rel in reversed(rec.get("dirs", [])):
            try:
                if rec.get("steam_pid") and (d / rel).resolve() != d / rel:
                    continue
                (d / rel).rmdir()       # only if empty: never takes anything of the game's
            except OSError:
                pass
        pre = set(rec.get("pre_runtime", []))
        # With only ReShade in, these belong to an OptiScaler the user added.
        for name in () if rec.get("method") == "reshade" else _RUNTIME_FILES:
            p = d / name
            if name in pre or not (p.exists() or p.is_symlink()):
                continue
            try:
                data.mkdir(parents=True, exist_ok=True)
                old = data / name
                if old.is_dir():
                    shutil.rmtree(old, ignore_errors=True)
                elif old.exists():
                    old.unlink()
                shutil.move(str(p), str(old))
            except OSError:
                pass
        if retry or not _directory_matches(d, rec):
            return
        state.pop(gid, None)
        _save_state(state)
    what = "reshade        " if rec.get("method") == "reshade" else "optiscaler     "
    _NAGOLog.launch(f"{what}removed from {d}")
    _report_reshade(rec)
    if any(t[1] == "LogFileName" for t in rec.get("tweaks", [])) or \
            (rec.get("log_tweaks") or {}).get("LogFileName"):
        log = data / "OptiScaler.log"
        try:
            loaded = log.is_file() and log.stat().st_mtime >= float(rec.get("started", 0)) - 1
        except OSError:
            loaded = False
        if loaded:
            _NAGOLog.launch(f"optiscaler     it loaded this run — log: {log}")
        else:
            hint = ("The ASI loader may not have started — try another loader name "
                    "in Edit → Display, or a plain DLL name."
                    if rec.get("method") == "asi" else
                    "The game may ignore that file name — pick another in Edit → Display, "
                    "or try OptiScaler.asi.")
            _NAGOLog.launch("[warn] optiscaler    it did NOT load this run (no log written). "
                            + hint + " OptiScaler's wiki page for the game lists what works.")


def _report_reshade(rec: dict) -> None:
    """ReShade starts a new log each time it loads."""
    rs = rec.get("reshade")
    if not rs:
        return
    try:
        loaded = Path(rs["log"]).stat().st_mtime >= rs["started"] - 1
    except OSError:
        loaded = False
    if loaded:
        _NAGOLog.launch(f"reshade        it loaded this run — log: {rs['log']}")
    elif rs["dll"] == "ReShade64.dll":
        _NAGOLog.launch("[warn] reshade       it did NOT load this run. OptiScaler loads it, "
                        "so check that OptiScaler itself loaded.")
    else:
        _NAGOLog.launch(f"[warn] reshade       it did NOT load this run as {rs['dll']}. "
                        "Pick another name in Edit → Game → Load as.")


def steam_cleanup(gid, gen, *, owner=False, background=False):
    """Wait for a stable quiet interval. Hand off slow exits to a watcher.
    Never hold the deployment lock while polling or sleeping."""
    quiet = None
    helpers = None
    retries = 0
    while True:
        rec = _load_state().get(gid)
        if not rec or rec.get("gen") != gen or not rec.get("steam_pid"):
            return True
        if not _directory_matches(Path(rec["dir"]), rec):
            return False  # Keep the record for the next launch or sweep.
        if _steam_active(rec) and not (owner and rec["steam_pid"] == os.getpid()):
            activity = "busy"
        else:
            activity = steam_activity(rec.get("pfx", ""))
        now = time.monotonic()
        if activity == "busy":
            quiet = helpers = None
        else:
            if quiet is None or (helpers is not None and activity == "idle"):
                quiet = now
            if activity == "helpers":
                helpers = now if helpers is None else helpers
            else:
                helpers = None
            # A quiet prefix after Proton's waitforexitandrun is normally final.
            # Persistent clients get a longer window to complete their handoff.
            if (helpers is None and now - quiet >= 5) or (helpers is not None and now - helpers >= 30):
                _undeploy(gid, generation=gen, wrapper=owner)
                if gid not in _load_state():
                    return True
                if not background or retries >= 2:
                    return False
                retries += 1
                time.sleep(60)
                continue
        if not background and activity != "idle":
            return False
        time.sleep(5 if background else 2.5)


def optiscaler_cleanup_when_idle(gid, wineprefix: str, gen: int) -> None:
    """Undeploy once nothing runs in the game's prefix any more. Waiting for
    the prefix, not the process NAGO started, matters: a store-launcher game
    can hand off to its launcher and exit while the game itself starts later.
    Runs in a daemon thread; a newer launch of the same game (new gen) wins."""
    gid = str(gid)

    def _wait():
        time.sleep(3)
        idle = tries = 0
        while True:
            with _STATE_LOCK:
                rec = _load_state().get(gid)
                if not rec or rec.get("gen") != gen:
                    return
                # Two idle checks in a row (5 s apart), so a launcher that
                # quits a moment before it starts the game doesn't count.
                idle = idle + 1 if (not wineprefix or _prefix_busy(wineprefix) == 0) else 0
                if idle >= 2:
                    if _steam_active(rec):
                        idle = 0
                        continue
                    _undeploy(gid, generation=gen)
                    tries += 1
                    # Something couldn't be removed (a drive that went away):
                    # try again. After that, the next launch or start does.
                    if gid not in _load_state() or tries >= 3:
                        return
            time.sleep(60 if tries else 5)
    threading.Thread(target=_wait, daemon=True, name=f"optiscaler-cleanup-{gid}").start()


def reconcile_steam(gid, *, startup=False):
    """Retry interrupted deployment cleanup even if Off removes the wrapper."""
    gid = str(gid)
    rec = _load_state().get(gid)
    if rec and rec.get("steam_pid") and (startup or not _steam_active(rec)):
        threading.Thread(target=steam_cleanup, args=(gid, rec["gen"]),
                         kwargs={"background": True}, daemon=True,
                         name=f"steam-cleanup-{gid}").start()


def optiscaler_sweep_stale() -> None:
    """At startup: clean up after runs NAGO didn't see finish (crash, power
    loss, NAGO closed while the game ran). A prefix still in use is waited on."""
    with _STATE_LOCK:
        state = _load_state()
    for gid, rec in state.items():
        if gid.startswith("_") or not isinstance(rec, dict):
            continue
        if rec.get("steam_pid"):
            reconcile_steam(gid, startup=True)
        else:
            optiscaler_cleanup_when_idle(gid, rec.get("pfx", ""), rec.get("gen"))


def optiscaler_forget_game(gid) -> None:
    """An entry was removed from NAGO: undo any deployment, drop its data."""
    if _load_state().get(str(gid), {}).get("steam_pid"):
        reconcile_steam(gid)
        return
    _undeploy(str(gid))
    if str(gid) in _load_state():
        return
    shutil.rmtree(_game_data_dir(gid), ignore_errors=True)


# ── The game's saved OptiScaler.ini (Edit dialog buttons) ─────────────────────
def optiscaler_game_ini(gid) -> "Path | None":
    """The ini to edit for this game: the live copy in the game folder while
    the game runs (OptiScaler reads that one), otherwise NAGO's saved copy,
    made from OptiScaler's defaults when the game has none yet."""
    gid = str(gid)
    with _STATE_LOCK:
        rec = _load_state().get(gid)
    if rec and rec.get("ini"):
        live = Path(rec.get("dir", "")) / "OptiScaler.ini"
        if live.is_file():
            return live
    ini = _game_data_dir(gid) / "OptiScaler.ini"
    if not ini.is_file():
        src = optiscaler_installed_dir()
        if src is None:
            return None
        ini.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / "OptiScaler.ini", ini)
    return ini


def optiscaler_reset_ini(gid) -> str:
    """Drop the game's saved settings, so the next run starts from
    OptiScaler's defaults. '' on success, else why not."""
    gid = str(gid)
    with _STATE_LOCK:
        if gid in _load_state():
            return "The game is running (or NAGO is still cleaning up after it) — close it first."
        try:
            ini = _game_data_dir(gid) / "OptiScaler.ini"
            if ini.is_file():
                from .recovery import snapshot
                snapshot("reset-optiscaler", entry_id=gid, ini=ini)
            ini.unlink(missing_ok=True)
        except OSError as e:
            return str(e)
    return ""
