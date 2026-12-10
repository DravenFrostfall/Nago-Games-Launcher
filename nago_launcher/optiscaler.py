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


def _log_tweaks(gid) -> dict:
    """Ini values NAGO sets for a run when the game's ini leaves them on auto:
    a log file (Info level — the default, Trace, is heavy) written straight
    into NAGO's per-game folder, whatever folder the game runs from. That log
    is how NAGO tells whether OptiScaler actually loaded."""
    log = _game_data_dir(gid) / "OptiScaler.log"
    return {"LogToFile": "true", "LogLevel": "2",
            "LogFileName": "Z:" + str(log).replace("/", "\\")}


def _apply_log_tweaks(ini_text: str, gid) -> "tuple[str, dict]":
    applied = {}
    for k, v in _log_tweaks(gid).items():
        if (_ini_get(ini_text, "Log", k) or "").lower() == "auto":
            ini_text = _ini_set(ini_text, "Log", k, v)
            applied[k] = v
    return ini_text, applied


def _revert_log_tweaks(ini_text: str, applied: dict) -> str:
    """Put NAGO's run-only values back to auto before the ini is saved as the
    game's own — unless the user changed them in the overlay meanwhile."""
    for k, v in applied.items():
        if (_ini_get(ini_text, "Log", k) or "") == v:
            ini_text = _ini_set(ini_text, "Log", k, "auto")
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
                self.progress.emit("Already up to date.")
                self.finished_ok.emit(tag)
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
    """Latest stable release tag — button-triggered only, never on Settings open."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            self.got_version.emit(_latest_release()[0])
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


def optiscaler_blocker(game: dict, dll_name: str) -> str:
    """Why OptiScaler can't go into this game's folder under dll_name, or ''."""
    d = optiscaler_target_dir(game)
    if d is None:
        return ""
    p = d / dll_name
    if (p.exists() or p.is_symlink()) and not _is_ours(p):
        return f"The game folder already has its own {dll_name}"
    ini = d / "OptiScaler.ini"
    if ini.exists() and str(game.get("id", "")) not in _load_state():
        return "The game folder already has its own OptiScaler install"
    return ""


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


def optiscaler_deploy(game: dict, dll_name: str, wineprefix: str) -> "int | None":
    """Link OptiScaler into the game's exe folder for this run.

    Returns a generation number to hand to optiscaler_cleanup_when_idle(), or
    None when nothing was deployed (the reason is in the launch log). Files
    the game folder already has are never touched: a game's own copy of e.g.
    libxess.dll stays and is used instead of OptiScaler's."""
    gid = str(game.get("id", ""))
    src = optiscaler_installed_dir()
    if src is None:
        _NAGOLog.launch("[warn] optiscaler    on for this game but not installed — "
                        "Settings → Tools → OptiScaler")
        return None
    if dll_name not in OPTISCALER_DLL_NAMES:
        _NAGOLog.launch(f"[warn] optiscaler    unknown file name {dll_name!r} — skipped")
        return None
    target = optiscaler_target_dir(game)
    if target is None:
        _NAGOLog.launch("[warn] optiscaler    game folder not found — skipped")
        return None
    with _STATE_LOCK:
        # A record left over from an earlier run of this game goes first.
        if gid in _load_state():
            _undeploy(gid)
        why = optiscaler_blocker(game, dll_name)
        if why:
            _NAGOLog.launch(f"[warn] optiscaler    {why} — OptiScaler not added. "
                            "Pick another file name in Edit → Display, or remove that file.")
            return None
        pre_runtime = [n for n in _RUNTIME_FILES if (target / n).exists()]
        state = _load_state()
        gen = int(state.get("_gen", 0)) + 1
        rec = {"dir": str(target), "created": [], "ini": False, "pfx": wineprefix,
               "gen": gen, "version": src.name, "pre_runtime": pre_runtime,
               "started": time.time(), "log_tweaks": {}}
        state["_gen"] = gen
        state[gid] = rec
        _save_state(state)          # written first, so a crash mid-way is still cleaned up
        kept = []
        failed = None
        try:
            for entry in sorted(src.iterdir()):
                low = entry.name.lower()
                if low in _NOT_DEPLOYED or low.startswith("!!"):
                    continue
                dest = target / entry.name
                if dest.exists() or dest.is_symlink():
                    if _is_ours(dest):
                        dest.unlink()
                    else:
                        kept.append(entry.name)
                        continue
                os.symlink(entry, dest)
                rec["created"].append(entry.name)
            dest = target / dll_name
            if _is_ours(dest):
                dest.unlink()
            os.symlink(src / "OptiScaler.dll", dest)
            rec["created"].append(dll_name)
            ini = _game_data_dir(gid) / "OptiScaler.ini"
            if not ini.is_file():
                ini.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src / "OptiScaler.ini", ini)
            text, rec["log_tweaks"] = _apply_log_tweaks(_read_ini(ini), gid)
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
    _NAGOLog.launch(f"optiscaler     {src.name} as {dll_name} in {target}"
                    + (f" (game's own kept: {', '.join(kept)})" if kept else ""))
    return gen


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
                        _write_ini(data / "OptiScaler.ini",
                                   _revert_log_tweaks(_read_ini(ini), rec.get("log_tweaks") or {}))
                    ini.unlink()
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
    if (rec.get("log_tweaks") or {}).get("LogFileName"):
        log = data / "OptiScaler.log"
        try:
            loaded = log.is_file() and log.stat().st_mtime >= float(rec.get("started", 0)) - 1
        except OSError:
            loaded = False
        if loaded:
            _NAGOLog.launch(f"optiscaler     it loaded this run — log: {log}")
        else:
            _NAGOLog.launch("[warn] optiscaler    it did NOT load this run (no log written). "
                            f"The game may ignore {', '.join(n for n in rec.get('created', []) if n.lower() in OPTISCALER_DLL_NAMES) or 'that file name'} — "
                            "pick another file name in Edit → Display (check OptiScaler's wiki page for the game).")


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
