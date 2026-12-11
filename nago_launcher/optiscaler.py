"""OptiScaler managed by NAGO: download/update it, and put it next to a game's
exe only while that game runs.

Why NAGO does this itself instead of Proton's PROTON_USE_OPTISCALER: Proton
installs OptiScaler prefix-wide (drive_c/windows/system32/umu), so every
program in the prefix that draws through DirectX loads it, including store
launchers (Rockstar, EA, Ubisoft). OptiScaler's own install method puts it in
the game's exe folder, so only the game loads it. NAGO does exactly that, with
links instead of copies, and takes them out again once the game has closed.

Layout:
  OPTISCALER_HOME/versions/<tag>/   one extracted release (shared by all games)
  OPTISCALER_HOME/asi-loader/<tag>/ Ultimate ASI Loader (dinput8.dll), for the
                                    OptiScaler.asi load method
  OPTISCALER_HOME/optipatcher/<id>/ OptiPatcher.asi (an OptiScaler plugin)
  OPTISCALER_HOME/deployed.json     what is currently linked into which folder
  OPTISCALER_GAMES/<game id>/       that game's OptiScaler.ini and last logs
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import hashlib
import zipfile
from pathlib import Path

from PyQt6.QtCore import pyqtSignal

from .common import OPTISCALER_GAMES, OPTISCALER_HOME, _requests
from .logs import _NAGOLog
from .db import load_config, merge_save_config
from .threads import _NAGOThread
from .prefix import _norm_prefix_path
from .upscalers import OPTISCALER_DLL_NAMES


_OPTISCALER_RELEASES_API = "https://api.github.com/repos/optiscaler/OptiScaler/releases"
# Stable releases ship one archive, e.g. Optiscaler_0.9.5-final.20261116.7z
_OPTISCALER_ASSET_RE = re.compile(r"^optiscaler_.+\.7z$", re.IGNORECASE)

_VERSIONS = OPTISCALER_HOME / "versions"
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
# OptiScaler 0.9.5's [Plugins] Path default; LoadAsiPlugins=true makes it load
# the *.asi there. Not a folder an ASI loader scans, so it never loads twice.
_PATCHER_SUBDIR = Path("OptiScaler") / "plugins"


def parse_opti_setting(value: str) -> dict:
    """The game's saved OptiScaler choice (the optiscaler_dll column):
    'winmm.dll'                    — OptiScaler under that name
    'asi:auto' / 'asi:dinput8.dll' — OptiScaler.asi + an ASI loader
    either one + '+optipatcher'    — with OptiPatcher."""
    v = (value or "").strip()
    patcher = v.endswith("+optipatcher")
    if patcher:
        v = v[:-len("+optipatcher")]
    if v.startswith("asi:"):
        return {"method": "asi", "dll": "", "loader": v[4:] or "auto", "patcher": patcher}
    return {"method": "dll" if v else "", "dll": v, "loader": "", "patcher": patcher}


def make_opti_setting(method: str, dll: str = "", loader: str = "auto",
                      patcher: bool = False) -> str:
    v = f"asi:{loader or 'auto'}" if method == "asi" else (dll or "")
    return (v + "+optipatcher") if (v and patcher) else v


# ── Installed version ─────────────────────────────────────────────────────────
def optiscaler_installed_dir() -> "Path | None":
    """Folder of the installed release, or None when OptiScaler isn't installed."""
    tag = (load_config().get("optiscaler_version") or "").strip()
    if not tag:
        return None
    d = _VERSIONS / tag
    return d if (d / "OptiScaler.dll").is_file() else None


def get_optiscaler_version() -> str:
    """Installed release tag (e.g. 'v0.9.5'), or '' when not installed."""
    d = optiscaler_installed_dir()
    return d.name if d else ""


def asi_loader_file() -> "Path | None":
    tag = (load_config().get("optiscaler_asi_loader") or "").strip()
    f = _ASI_HOME / tag / "dinput8.dll" if tag else None
    return f if f and f.is_file() else None


def optipatcher_file() -> "Path | None":
    tag = (load_config().get("optiscaler_optipatcher") or "").strip()
    f = _PATCHER_HOME / tag / _PATCHER_ASSET if tag else None
    return f if f and f.is_file() else None


def optiscaler_extras_text() -> str:
    """Tooltip line for Settings: the ASI loader bundled with OptiScaler."""
    a = (load_config().get("optiscaler_asi_loader") or "") if asi_loader_file() else ""
    return f"ASI loader, for ASI mode: {a or 'not installed'}"


def optiscaler_bundle_current() -> str:
    """What's installed, as one comparable key: 'opti|asi'."""
    return "|".join([get_optiscaler_version(),
                     (load_config().get("optiscaler_asi_loader") or "") if asi_loader_file() else ""])


def optiscaler_bundle_diff(current: str, latest: str) -> str:
    """Short text for what an update would change, or '' when nothing."""
    cur = (current.split("|") + ["", ""])[:2]
    new = (latest.split("|") + ["", ""])[:2]
    out = []
    if new[0] and cur[0].lstrip("v") != new[0].lstrip("v"):
        out.append(f"{cur[0] or '—'} → {new[0]}")
    if new[1] and cur[1] != new[1]:
        out.append("ASI loader")
    return " · ".join(out)


def get_optipatcher_version() -> str:
    """Installed OptiPatcher build ('2026-12-10-8b0898b3'), or ''."""
    return (load_config().get("optiscaler_optipatcher") or "") if optipatcher_file() else ""


# ── Who runs OptiScaler: NAGO or Proton ───────────────────────────────────────
# Settings → Tools. 'nago' (default): NAGO's copy beside the game's exe, game
# only. 'proton': PROTON_USE_OPTISCALER — the Proton build (GE-Proton 11+,
# Proton-CachyOS) fetches and installs its own copy prefix-wide, so store
# launchers load it too, and only these names exist in its package. NAGO also
# falls back to Proton's when it is set to manage OptiScaler but NAGO's copy
# isn't installed — nothing is downloaded behind your back.
PROTON_OPTISCALER_NAMES = ("dxgi.dll", "d3d12.dll", "dbghelp.dll", "winmm.dll")


def optiscaler_manager() -> str:
    return "proton" if load_config().get("optiscaler_manager") == "proton" else "nago"


def optiscaler_route() -> "tuple[str, str]":
    """('nago' | 'proton', why) for the next launch. why is '' for the
    configured route, else the reason for the fallback."""
    if optiscaler_manager() == "proton":
        return "proton", ""
    if optiscaler_installed_dir() is None:
        return "proton", "NAGO's OptiScaler isn't installed"
    return "nago", ""


def _game_data_dir(gid) -> Path:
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
    found = 0
    try:
        pids = [p for p in Path("/proc").iterdir() if p.name.isdigit()]
    except Exception:
        return 0
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
        except Exception:
            continue
        for item in raw.split(b"\x00"):
            if item.startswith(b"WINEPREFIX="):
                val = item[11:].decode("utf-8", "surrogateescape")
                if val and _norm_prefix_path(val) == want:
                    found += 1
                break
    return found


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


def _run_tweaks(gid, patcher: bool) -> list:
    """Ini values NAGO sets for one run, each only where the game's ini leaves
    it on auto: [section, key, value].
    - A log file (Info level — the default, Trace, is heavy) written straight
      into NAGO's per-game folder, whatever folder the game runs from. That
      log is how NAGO tells whether OptiScaler actually loaded.
    - With OptiPatcher: let OptiScaler load the *.asi in its plugins folder."""
    log = _game_data_dir(gid) / "OptiScaler.log"
    out = [["Log", "LogToFile", "true"], ["Log", "LogLevel", "2"],
           ["Log", "LogFileName", "Z:" + str(log).replace("/", "\\")]]
    if patcher:
        out.append(["Plugins", "LoadAsiPlugins", "true"])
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
def _latest_release() -> "tuple[str, str, str]":
    """(tag, download url, digest) of the newest stable release with a .7z."""
    r = _requests().get(_OPTISCALER_RELEASES_API,
                        headers={"Accept": "application/vnd.github+json"},
                        params={"per_page": 15}, timeout=15)
    r.raise_for_status()
    for rel in (r.json() or []):
        if rel.get("draft") or rel.get("prerelease"):
            continue
        for a in rel.get("assets", []):
            if _OPTISCALER_ASSET_RE.match(a.get("name", "")):
                return (rel.get("tag_name", "") or "unknown",
                        a.get("browser_download_url", ""), a.get("digest", "") or "")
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
        api, asset, home, key, label = _UASI_API, _UASI_ASSET, _ASI_HOME, "optiscaler_asi_loader", "ASI loader"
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


def _prune_old_versions(keep: str) -> None:
    """Delete releases no game is linked to any more."""
    in_use = {keep}
    with _STATE_LOCK:
        for rec in _load_state().values():
            in_use.add(rec.get("version", ""))
    try:
        for d in _VERSIONS.iterdir():
            if d.is_dir() and d.name not in in_use:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


class OptiScalerInstallWorker(_NAGOThread):
    """Downloads the newest stable OptiScaler release into OPTISCALER_HOME."""
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def run(self):
        tmp = OPTISCALER_HOME / "download.7z.tmp"
        work = None
        try:
            self.progress.emit("Querying releases…")
            tag, url, digest = _latest_release()
            if not url:
                self.failed.emit("No OptiScaler release with a .7z archive was found.\n\n"
                                 "The upstream asset naming may have changed.")
                return
            if get_optiscaler_version() == tag:
                self._extras(tag)
                return
            OPTISCALER_HOME.mkdir(parents=True, exist_ok=True)
            self.progress.emit(f"Downloading ({tag})…")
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
                            self.progress.emit(f"Downloading ({tag})… {(done * 100) // total}%")
            self.progress.emit("Verifying…")
            _verify_digest(tmp, digest)
            self.progress.emit("Unpacking…")
            work = _VERSIONS / f".unpack-{tag}"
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
            final = _VERSIONS / tag
            shutil.rmtree(final, ignore_errors=True)
            root.rename(final)
            shutil.rmtree(work, ignore_errors=True)
            work = None
            tmp.unlink(missing_ok=True)
            merge_save_config({"optiscaler_version": tag})
            _prune_old_versions(tag)
            self._extras(tag)
        except Exception as e:
            self.failed.emit(str(e))
        finally:
            try:
                tmp.unlink(missing_ok=True)
                if work is not None:
                    shutil.rmtree(work, ignore_errors=True)
            except Exception:
                pass


    def _extras(self, tag: str) -> None:
        """The ASI loader rides along with OptiScaler's own Install/Update
        (OptiPatcher has its own row). A failure there doesn't undo OptiScaler."""
        errs = [e for e in (_install_extra("asi", self.progress.emit),) if e]
        if errs:
            self.failed.emit(f"OptiScaler {tag} is installed, but:\n\n" + "\n".join(errs)
                             + "\n\nPress the button again later to retry.")
        else:
            self.finished_ok.emit(tag)


class OptiScalerLatestVersionWorker(_NAGOThread):
    """Latest versions as 'opti|asi' (see optiscaler_bundle_current) —
    button-triggered only, never on Settings open. '' when the check failed."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            opti = _latest_release()[0]
            asi = _gh_asset(_UASI_API, _UASI_ASSET)[0]
            self.got_version.emit(f"{opti}|{asi}" if opti else "")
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
    """A link NAGO made, pointing into its OptiScaler folder."""
    try:
        return path.is_symlink() and os.readlink(path).startswith(str(OPTISCALER_HOME) + os.sep)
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


def _taken(p: Path) -> bool:
    """A file of the game's own (or another mod's) — not a NAGO link."""
    return (p.exists() or p.is_symlink()) and not _is_ours(p)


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
    if (d / "OptiScaler.ini").exists() and gid not in _load_state():
        plan["blocker"] = "The game folder already has its own OptiScaler install"
        return plan
    if opt["method"] != "asi":
        if plan["dll"] and _taken(d / plan["dll"]):
            plan["blocker"] = f"The game folder already has its own {plan['dll']}"
        return plan
    if _taken(d / "OptiScaler.asi"):
        plan["blocker"] = "The game folder already has its own OptiScaler.asi"
        return plan
    want = opt["loader"]
    if want == "auto":
        for n in ASI_LOADER_NAMES:
            if _taken(d / n) and _looks_like_asi_loader(d / n):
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
        if _looks_like_asi_loader(d / want):
            plan["own_loader"] = True
            plan["info"] = (f"{want} in the game folder looks like an ASI loader — "
                            "OptiScaler.asi will load through it.")
        else:
            plan["blocker"] = (f"The game folder already has its own {want}, "
                               "and it isn't an ASI loader")
    else:
        plan["info"] = f"NAGO's ASI loader goes in as {want}."
    return plan


def optiscaler_blocker(game: dict, setting: str) -> str:
    """Why OptiScaler can't go into this game's folder with this setting, or ''."""
    return optiscaler_plan(game, setting)["blocker"]


# ── Deployment record ─────────────────────────────────────────────────────────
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
    with _STATE_LOCK:
        # A record left over from an earlier run of this game goes first.
        if gid in _load_state():
            _undeploy(gid)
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
        pre_runtime = [n for n in _RUNTIME_FILES if (target / n).exists()]
        state = _load_state()
        gen = int(state.get("_gen", 0)) + 1
        rec = {"dir": str(target), "created": [], "dirs": [], "ini": False,
               "pfx": wineprefix, "gen": gen, "version": src.name,
               "pre_runtime": pre_runtime, "started": time.time(), "tweaks": [],
               "extras": [], "method": opt["method"]}
        state["_gen"] = gen
        state[gid] = rec
        _save_state(state)          # written first, so a crash mid-way is still cleaned up
        kept = []
        failed = None

        def _link(src_path: Path, rel: str):
            dest = target / rel
            if _is_ours(dest):
                dest.unlink()
            os.symlink(src_path, dest)
            rec["created"].append(rel)
        try:
            for entry in sorted(src.iterdir()):
                low = entry.name.lower()
                if low in _NOT_DEPLOYED or low.startswith("!!"):
                    continue
                dest = target / entry.name
                if _taken(dest):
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
                _read_ini(ini), _run_tweaks(gid, patcher_src is not None))
            _write_ini(target / "OptiScaler.ini", text)
            rec["ini"] = True
        except OSError as e:
            # Typically a drive that can't hold symlinks (exFAT, FAT32).
            failed = e
        finally:
            state = _load_state()
            state[gid] = rec
            _save_state(state)
        if failed is not None:
            _undeploy(gid)          # takes back whatever was linked before the failure
            _NAGOLog.launch(f"[warn] optiscaler    couldn't link it into {target} ({failed.strerror or failed}). "
                            "The game's drive may not support links (exFAT/FAT32) — "
                            "game started without OptiScaler.")
            return None
    how = (f"as OptiScaler.asi via {'the game’s own' if plan['own_loader'] else 'NAGO’s'} "
           f"ASI loader ({plan['loader']})" if opt["method"] == "asi" else f"as {plan['dll']}")
    _NAGOLog.launch(f"optiscaler     {src.name} {how}"
                    + (" + OptiPatcher" if patcher_src is not None and
                       str(_PATCHER_SUBDIR / _PATCHER_ASSET) in rec["created"] else "")
                    + f" in {target}"
                    + (f" (game's own kept: {', '.join(kept)})" if kept else ""))
    overrides = [plan["loader"] if opt["method"] == "asi" else plan["dll"]]
    return {"gen": gen, "overrides": [n[:-4] for n in overrides if n.lower().endswith(".dll")]}


def _undeploy(gid: str) -> None:
    """Take a game's OptiScaler back out of its folder. Saves the game's
    OptiScaler.ini (OptiScaler writes overlay changes there) and moves the
    run's logs into OPTISCALER_GAMES/<id>/."""
    with _STATE_LOCK:
        state = _load_state()
        rec = state.get(gid)
        if not rec:
            return
        d = Path(rec.get("dir", ""))
        for name in rec.get("created", []):
            p = d / name
            if _is_ours(p):
                try:
                    p.unlink()
                except OSError:
                    pass
        data = _game_data_dir(gid)
        if rec.get("ini"):
            ini = d / "OptiScaler.ini"
            try:
                if ini.is_file() and not ini.is_symlink():
                    data.mkdir(parents=True, exist_ok=True)
                    if ini.stat().st_size > 0:
                        tw = rec.get("tweaks") or [["Log", k, v] for k, v in
                                                   (rec.get("log_tweaks") or {}).items()]
                        _write_ini(data / "OptiScaler.ini", _revert_tweaks(_read_ini(ini), tw))
                    ini.unlink()
            except OSError:
                pass
        for rel in reversed(rec.get("dirs", [])):
            try:
                (d / rel).rmdir()       # only if empty: never takes anything of the game's
            except OSError:
                pass
        pre = set(rec.get("pre_runtime", []))
        for name in _RUNTIME_FILES:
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
        state.pop(gid, None)
        _save_state(state)
    _NAGOLog.launch(f"optiscaler     removed from {d}")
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


def optiscaler_cleanup_when_idle(gid, wineprefix: str, gen: int) -> None:
    """Undeploy once nothing runs in the game's prefix any more. Waiting for
    the prefix, not the process NAGO started, matters: a store-launcher game
    can hand off to its launcher and exit while the game itself starts later.
    Runs in a daemon thread; a newer launch of the same game (new gen) wins."""
    gid = str(gid)

    def _wait():
        time.sleep(3)
        idle = 0
        while True:
            with _STATE_LOCK:
                rec = _load_state().get(gid)
                if not rec or rec.get("gen") != gen:
                    return
                # Two idle checks in a row (5 s apart), so a launcher that
                # quits a moment before it starts the game doesn't count.
                idle = idle + 1 if (not wineprefix or _prefix_busy(wineprefix) == 0) else 0
                if idle >= 2:
                    _undeploy(gid)
                    return
            time.sleep(5)
    threading.Thread(target=_wait, daemon=True, name=f"optiscaler-cleanup-{gid}").start()


def optiscaler_sweep_stale() -> None:
    """At startup: clean up after runs NAGO didn't see finish (crash, power
    loss, NAGO closed while the game ran). A prefix still in use is waited on."""
    with _STATE_LOCK:
        state = _load_state()
    for gid, rec in state.items():
        if gid.startswith("_") or not isinstance(rec, dict):
            continue
        optiscaler_cleanup_when_idle(gid, rec.get("pfx", ""), rec.get("gen"))


def optiscaler_forget_game(gid) -> None:
    """An entry was removed from NAGO: undo any deployment, drop its data."""
    _undeploy(str(gid))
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
            (_game_data_dir(gid) / "OptiScaler.ini").unlink(missing_ok=True)
        except OSError as e:
            return str(e)
    return ""
