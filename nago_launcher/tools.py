"""External tools (umu, winetricks, ludusavi, comet): install/update workers, version checks and the umu environment."""

import hashlib
import os
import platform
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal

from .config import get_setting, merge_config_map, merge_save_config, read_config
from .common import (
    _requests, LUDUSAVI_BIN, LUDUSAVI_CONFIG_DIR, LUDUSAVI_HOME, THUMB_CACHE,
    TOOLS_HOME, UMU_BIN, UMU_HOME, WINETRICKS_BIN, WINETRICKS_URL,
)
from .logs import _NAGOLog
from .db import steam_bulk_playtime_fetch
from .gog import COMET_BIN, COMET_HOME, gog_login, GOGAuthError, UMU_DEFAULT_SENTINEL
from .prefix import NAGO_MANAGED_ENV
from .display import _hdr_capable_connectors
from .threads import _NAGOThread


class _HDRScanWorker(_NAGOThread):
    """One-shot worker that scans HDR-capable monitors off the GUI thread.

    Wraps `_hdr_capable_connectors` + EDID model-name resolution. Emits a list
    of "DP-1 — Monitor Model" formatted strings when done. Always parentless —
    parenting a QThread to a dialog causes Qt to destroy the worker before
    accept/reject teardown runs, which segfaults if the worker is still active.

    Callers must keep a reference to the worker until it finishes (use the
    class-level _keepalive set) and tolerate the dialog being destroyed while
    the worker is mid-run (the slot uses try/except RuntimeError on the widget).
    """
    result_ready = pyqtSignal(list)

    # Class-level keepalive set so the GC doesn't collect a parentless worker
    # while it's running. Workers remove themselves on finished.
    _keepalive: set = set()

    def run(self):
        out: list[str] = []
        try:
            for _con in _hdr_capable_connectors():
                _model = self._edid_model(_con)
                out.append(f"{_con}{(' — ' + _model) if _model else ''}")
        except Exception:
            pass
        self.result_ready.emit(out)

    @staticmethod
    def _edid_model(connector: str) -> str:
        drm = Path("/sys/class/drm")
        try:
            for entry in drm.iterdir():
                if re.search(rf"-{re.escape(connector)}$", entry.name):
                    data = (entry / "edid").read_bytes()
                    for i in range(4):
                        offset = 54 + i * 18
                        block = data[offset:offset + 18]
                        if len(block) >= 18 and block[3] == 0xFC:
                            return block[5:18].decode("ascii", errors="replace").strip().rstrip("\n").strip()
        except Exception:
            pass
        return ""


# Shared constants for umu GitHub release fetching — used by both
# UmuInstallWorker and UmuLatestVersionWorker so neither duplicates them.
_UMU_RELEASES_API = "https://api.github.com/repos/Open-Wine-Components/umu-launcher/releases"
_UMU_ZIPAPP_RE    = re.compile(r"^umu-launcher-.+-zipapp\.tar(\.gz|\.xz)?$")


class UmuInstallWorker(_NAGOThread):
    """
    Downloads the prebuilt umu-run zipapp from upstream GitHub releases.
    The asset is a small tar archive named umu-launcher-<ver>-zipapp.tar
    that contains a single file 'umu-run' (a self-contained Python zipapp).
    """
    progress    = pyqtSignal(str)   # status text
    finished_ok = pyqtSignal(str)   # version on success
    failed      = pyqtSignal(str)   # error message

    def run(self):
        try:
            self.progress.emit("Checking…")
            r = _requests().get(
                _UMU_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 30},
                timeout=15,
            )
            r.raise_for_status()
            releases = r.json()
            if not isinstance(releases, list) or not releases:
                self.failed.emit("No releases returned from GitHub.")
                return

            # Walk newest-first looking for the zipapp tarball
            asset_url    = None
            asset_digest = None         # GitHub's "sha256:abc…" format if available
            tag          = None
            zipapp_re    = _UMU_ZIPAPP_RE

            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    name = a.get("name", "")
                    if zipapp_re.match(name) or name == "umu-run":
                        asset_url    = a.get("browser_download_url")
                        asset_digest = a.get("digest", "")  # may be empty
                        tag          = rel.get("tag_name", "unknown")
                        break
                if asset_url:
                    break

            if not asset_url:
                self.failed.emit(
                    "No release contains a downloadable umu-run zipapp.\n\n"
                    "The upstream distribution format may have changed again. "
                    "You can install umu-launcher via your distro's package manager instead."
                )
                return

            # Skip download if the installed version already matches latest.
            if UMU_BIN.exists() and tag:
                current = (read_config("umu_version") or "").strip()
                if current.lstrip("v") == tag.lstrip("v"):
                    self.progress.emit("Up to date")
                    self.finished_ok.emit(tag)
                    return

            UMU_HOME.mkdir(parents=True, exist_ok=True)
            tmp_path = UMU_HOME / "umu-download.tmp"

            # Download
            asset_name = asset_url.rsplit("/", 1)[-1]
            self.progress.emit("Downloading…")
            with _requests().get(asset_url, stream=True, timeout=120) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                done  = 0
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            pct = (done * 100) // total
                            self.progress.emit(f"Downloading {pct}%")

            # Verify checksum if GitHub returned one (e.g. "sha256:138ce4b…")
            if asset_digest and ":" in asset_digest:
                self.progress.emit("Verifying…")
                algo, expected = asset_digest.split(":", 1)
                expected = expected.strip().lower()
                if algo.lower() in ("sha256", "sha512", "sha1"):
                    h = hashlib.new(algo.lower())
                    with open(tmp_path, "rb") as f:
                        for chunk in iter(lambda: f.read(64 * 1024), b""):
                            h.update(chunk)
                    actual = h.hexdigest()
                    if expected and expected != actual:
                        tmp_path.unlink(missing_ok=True)
                        self.failed.emit(
                            "Checksum mismatch — the download may be corrupted.\n"
                            f"Expected ({algo}): {expected[:32]}…\nActual:   {actual[:32]}…"
                        )
                        return

            # Publish umu-run atomically so concurrent launches see a complete file and a
            # failed update leaves the installed version usable.
            _new_bin = UMU_BIN.with_name(UMU_BIN.name + ".new")
            if asset_name == "umu-run":
                tmp_path.chmod(0o755)
                os.replace(tmp_path, UMU_BIN)
            else:
                self.progress.emit("Extracting…")
                # Determine open mode from extension
                if asset_name.endswith(".tar.gz"):
                    mode = "r:gz"
                elif asset_name.endswith(".tar.xz"):
                    mode = "r:xz"
                else:
                    mode = "r:"
                with tarfile.open(tmp_path, mode) as tf:
                    # Find any member whose basename is 'umu-run'
                    target_member = None
                    for m in tf.getmembers():
                        if m.isfile() and Path(m.name).name == "umu-run":
                            target_member = m
                            break
                    if target_member is None:
                        tmp_path.unlink(missing_ok=True)
                        self.failed.emit(
                            f"Archive {asset_name} did not contain a 'umu-run' file."
                        )
                        return
                    extracted_io = tf.extractfile(target_member)
                    if extracted_io is None:
                        tmp_path.unlink(missing_ok=True)
                        self.failed.emit("Could not read umu-run from the archive.")
                        return
                    with open(_new_bin, "wb") as out:
                        shutil.copyfileobj(extracted_io, out)
                _new_bin.chmod(0o755)
                os.replace(_new_bin, UMU_BIN)
                tmp_path.unlink(missing_ok=True)

            UMU_BIN.chmod(0o755)
            merge_save_config({"umu_version": tag})
            self.finished_ok.emit(tag)
        except Exception as e:
            # Don't leave a partial download or a half-written new file behind.
            for _junk in (UMU_HOME / "umu-download.tmp",
                          UMU_BIN.with_name(UMU_BIN.name + ".new")):
                try:
                    _junk.unlink(missing_ok=True)
                except OSError:
                    pass
            self.failed.emit(str(e))


class UmuLatestVersionWorker(_NAGOThread):
    """Quickly fetches the latest available umu release tag from GitHub."""
    got_version = pyqtSignal(str)  # tag string, or '' on failure

    def run(self):
        try:
            r = _requests().get(
                _UMU_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 10},
                timeout=10,
            )
            r.raise_for_status()
            releases = r.json() or []
            zipapp_re = _UMU_ZIPAPP_RE
            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    name = a.get("name", "")
                    if zipapp_re.match(name) or name == "umu-run":
                        self.got_version.emit(rel.get("tag_name", ""))
                        return
            self.got_version.emit("")
        except Exception as e:
            _NAGOLog.session(f"[warn] UmuLatestVersionWorker: {e}")
            self.got_version.emit("")


class UmuVersionSubprocessWorker(_NAGOThread):
    """Runs `umu-run --version` in a background thread for system installs.
    Emits got_version(str) with the version string, or 'installed' on failure.
    The answer is remembered until the program file changes, not asked again
    on every start."""
    got_version = pyqtSignal(str)

    def run(self):
        binary = shutil.which("umu-run")
        if not binary:
            self.got_version.emit("")
            return
        try:
            real = os.path.realpath(binary)
            key = f"{real}|{os.stat(real).st_mtime_ns}"
            memo = read_config("umu_sys_version")
            if isinstance(memo, dict) and memo.get("key") == key and memo.get("ver"):
                self.got_version.emit(memo["ver"])
                return
            out = subprocess.run([binary, "--version"],
                                 capture_output=True, text=True, timeout=5)
            text = (out.stdout + out.stderr).strip()
            for line in text.splitlines():
                line = line.strip()
                if not line or line.lower().startswith(("usage", "error")):
                    continue
                if out.returncode == 0:
                    merge_save_config({"umu_sys_version": {"key": key, "ver": line}})
                self.got_version.emit(line)
                return
        except Exception as e:
            _NAGOLog.session(f"[warn] UmuVersionSubprocessWorker: umu-run --version failed: {e}")
        self.got_version.emit("installed")


class SteamPlaytimeWorker(_NAGOThread):
    """Fetch Steam bulk playtime in a background thread.
    Emits done(dict) where dict is {str(appid): int(minutes)}.
    Emits nothing on failure — caller treats missing key as 0."""
    done = pyqtSignal(dict)

    def __init__(self, api_key: str):
        super().__init__()
        self._api_key = api_key

    def run(self):
        result = steam_bulk_playtime_fetch(self._api_key)
        self.done.emit(result)


def _filesystem_share_root(path_str: str) -> str:
    """
    Find the host mount boundary a path lives on, for exposing it to umu's
    Steam Linux Runtime sandbox (pressure-vessel) via STEAM_COMPAT_LIBRARY_PATHS.

    umu runs Proton inside the same container Steam itself uses. That
    container exposes the user's entire $HOME by default, but only a
    subset of everything else on the host — a second game library on a
    separate drive/mount (e.g. /mnt/Games, /media/SomeDrive, a NAS mount)
    is invisible to the sandboxed process even though `if exist` checks
    against $HOME work fine. Files there can read as silently "missing" to
    anything running inside the sandbox.

    Paths already under $HOME return "" (nothing extra needed — already
    exposed). For anything else, this walks up from the given path to the
    nearest actual mount point (os.path.ismount) and returns that boundary.
    No specific location is ever assumed or hardcoded — this works for any
    library path on any system, derived fresh from whatever's actually
    being launched.

    Returns "" rather than "/" for anything that resolves to the root
    filesystem. The walk-up terminates at "/", which is itself always a
    mount point, so every outside-$HOME path on the root fs (/opt/...,
    /usr/..., or a non-existent /mnt/... once the existence walk-up drains)
    used to come back as "/" and get inserted into
    STEAM_COMPAT_LIBRARY_PATHS — handing pressure-vessel the entire host
    filesystem and defeating the sandbox it's supposed to be poking a
    targeted hole in. Only a real, non-root mount point is ever exposed.

    Consequence worth knowing: a game living on the root filesystem outside
    $HOME gets no explicit share entry now. That's deliberate — the fix for
    that layout is a genuine mount point or a path under $HOME, not blanket
    root exposure. The skip is logged so it's diagnosable rather than silent.
    """
    if not path_str:
        return ""
    try:
        p = Path(path_str)
        try:
            p = p.resolve()
        except Exception:
            pass
        try:
            home = Path.home()
            if p == home or home in p.parents:
                return ""
        except Exception:
            pass
        cur = p if p.is_dir() else p.parent
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        while cur != cur.parent and not os.path.ismount(cur):
            cur = cur.parent
        # Refuse the filesystem root. cur == cur.parent is true only at "/";
        # the str comparison additionally covers any exotic root spelling.
        if cur == cur.parent or str(cur) == os.sep:
            _NAGOLog.session(
                f"[warn] _filesystem_share_root: {path_str!r} resolves to the "
                f"root filesystem — refusing to share '/' with the sandbox. "
                f"Move it under $HOME or onto its own mount to expose it.")
            return ""
        # Belt and braces: only ever hand back a verified mount boundary.
        if not os.path.ismount(cur):
            _NAGOLog.session(
                f"[warn] _filesystem_share_root: {path_str!r} → {cur} is not a "
                f"mount point; not sharing.")
            return ""
        return str(cur)
    except Exception:
        return ""


def build_umu_env(base_env: dict, *, wineprefix: str, proton_path: str = "",
                  game_id: str = "", store: str = "",
                  extra_share_paths: "list[str] | None" = None,
                  disable_protonfixes: bool = False) -> dict:
    """Populate environment variables for umu-run. Modifies a copy of base_env.

    extra_share_paths: host paths actually being launched/touched this run
    (typically the game's or tool's exe_path) that may live outside $HOME.
    See _filesystem_share_root for why this matters — without it, umu's
    sandbox can silently fail to see files on a second drive/mount even
    though they're really there.

    disable_protonfixes: set PROTONFIXES_DISABLE=1 (official umu env var) to
    skip protonfixes' check pass entirely. NAGO never passes a GAMEID
    (protonfix system disabled — Option A), so the pass applies nothing yet
    still runs 2-3x per session (prefix setup, game run, teardown), popping
    the "Installing Game-specific fixes, please wait…" kdialog each time and
    risking a network stall on its umu-database lookup. Pure overhead — skip
    it for exe-running paths (game launch, installer run, Run in Prefix).
    NEVER set this for winetricks/winecfg (_get_prefix_tool_env): umu's
    winetricks integration is IMPLEMENTED BY protonfixes and dies with it.
    If the protonfix system is ever re-enabled (Option A reversal), lift
    this flag at the same time or per-game fixes will silently not apply.
    Per-game env_vars are merged AFTER this env at every call site, so a
    user-set PROTONFIXES_DISABLE=0 in a game's env field wins as an
    escape hatch.
    """
    env = dict(base_env)
    # ── Clear inherited values FIRST ──────────────────────────────────────
    # base_env comes from os.environ, so anything exported
    # into NAGO's own process (a shell profile, or Steam when NAGO is added as
    # a non-Steam game) was surviving into the child. Every assignment below is
    # conditional, so when NAGO intends a default it simply doesn't set the var
    # — leaving the inherited one in place and silently overriding the UI. The
    # UMU-Proton sentinel was the visible case: PROTONPATH from the parent won
    # over the runner picked in the dialog.
    #
    # NAGO_MANAGED_ENV is the canonical set of vars NAGO computes itself; the
    # launch path already refuses to let the Settings or per-game env fields
    # set them. Not clearing the inherited copies meant NAGO policed the user's
    # own env fields while leaving the parent-process leak wide open. Reuse
    # that one list so the two can't drift apart.
    for _k in NAGO_MANAGED_ENV:
        env.pop(_k, None)
    # PROTONFIXES_DISABLE is deliberately NOT in NAGO_MANAGED_ENV (a per-game
    # PROTONFIXES_DISABLE=0 is a documented escape hatch, merged in after this
    # function returns). But an inherited =1 would kill umu's winetricks
    # integration on exactly the paths that pass disable_protonfixes=False to
    # keep it alive. Clearing it here removes the leak without touching the
    # escape hatch, which is applied later and still wins.
    env.pop("PROTONFIXES_DISABLE", None)

    env["WINEPREFIX"] = wineprefix
    # PROTONPATH: empty / "umu" / "UMU-Proton" / the umu-default sentinel → set nothing,
    #   so umu uses (and auto-downloads) its UMU-Proton stable default;
    # "GE-Proton" → umu auto-downloads the latest GE-Proton; otherwise a full path.
    if proton_path and proton_path not in (UMU_DEFAULT_SENTINEL, "umu", "UMU-Proton"):
        env["PROTONPATH"] = proton_path
    if game_id:
        env["GAMEID"] = game_id
    if store:
        env["STORE"] = store
    if disable_protonfixes:
        env["PROTONFIXES_DISABLE"] = "1"

    # ── Sandbox filesystem exposure (dynamic — no hardcoded paths) ───────
    share_roots = set()
    for _p in [wineprefix, *(extra_share_paths or [])]:
        _root = _filesystem_share_root(_p)
        if _root:
            share_roots.add(_root)
    if share_roots:
        # Built purely from the roots NAGO computed for THIS launch. This used
        # to merge base_env's inherited STEAM_COMPAT_LIBRARY_PATHS, which meant
        # a stale Steam library list rode along into every prefix. Everything
        # actually needed is already derived from wineprefix + extra_share_paths.
        env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(sorted(share_roots))

    return env

# ── Launch speed: umu's per-launch network checks ───────────────────────────
# umu-run does two network round-trips on EVERY launch before Proton starts
# (umu-launcher source, umu_run.py / umu_runtime.py / umu_proton.py):
#  • the Steam Linux Runtime update check (setup_umu → _update_umu), skipped
#    when UMU_RUNTIME_UPDATE=0 — a first install still happens regardless;
#  • for the codename runners (PROTONPATH unset → UMU-Proton, or
#    PROTONPATH=GE-Proton) a GitHub API request for the latest release, and a
#    download when there is a newer one.
# NAGO lets each happen at most once a day: the rest of the day the runtime
# check is skipped and the auto runners are handed the newest build umu
# already installed. Stamps live in config["umu_checked"] (epoch seconds).
_UMU_CHECK_EVERY_S = 24 * 3600


def _umu_checked() -> dict:
    try:
        return dict(read_config("umu_checked") or {})
    except Exception:
        return {}


def _umu_since(key: str) -> "float | None":
    """Seconds since the last check of `key`, or None if never."""
    ts = _umu_checked().get(key)
    try:
        return max(0.0, time.time() - float(ts)) if ts else None
    except (TypeError, ValueError):
        return None


def _umu_mark(keys: list[str]) -> None:
    """Record attempts together on the UI thread after umu reaches startup."""
    try:
        merge_config_map("umu_checked", dict.fromkeys(keys, int(time.time())))
    except (OSError, ValueError, TypeError) as exc:
        _NAGOLog.session(f"[warn] Could not save umu check times ({type(exc).__name__})")


def _ago(sec: float) -> str:
    return f"{sec / 3600:.1f} h ago" if sec >= 3600 else f"{int(sec // 60)} min ago"


def _newest_local_auto_proton(kind: str) -> str:
    """The newest build umu has installed for an auto runner — where umu puts
    them: $XDG_DATA_HOME/Steam/compatibilitytools.d (umu_consts.STEAM_COMPAT),
    GE-ProtonX-Y for GE-Proton, UMU-Proton-X.Y-Z for UMU-Proton. Highest
    version wins, compared number by number. '' when none (umu then has to
    fetch one anyway)."""
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    d = base / "Steam" / "compatibilitytools.d"
    pat = (re.compile(r"^GE-Proton(\d+)-(\d+)$") if kind == "GE-Proton"
           else re.compile(r"^UMU-Proton-(\d[\d.\-]*)$"))
    best, best_key = "", ()
    try:
        entries = list(d.iterdir())
    except OSError:
        return ""
    for e in entries:
        m = pat.match(e.name)
        if not m or not (e / "proton").is_file():
            continue
        key = tuple(int(x) for x in re.findall(r"\d+", "-".join(m.groups())))
        if key > best_key:
            best, best_key = str(e), key
    return best


def local_proton_build(choice: str) -> str:
    """The installed build a Proton choice stands for: umu's auto choices map
    to the newest one it has fetched. '' when none is installed yet."""
    if choice in (UMU_DEFAULT_SENTINEL, "umu", "UMU-Proton"):
        return _newest_local_auto_proton("UMU-Proton")
    if choice == "GE-Proton":
        return _newest_local_auto_proton("GE-Proton")
    return choice or ""


def _game_shader_cache_dir(gid) -> Path:
    """Per-game shader cache, under NAGO's own cache dir (never the game's
    folder). Without it every game shares Mesa's one ~/.cache cache, 1 GB by
    default, and big games evict each other's shaders — recompiling them on
    the next launch (longer loads, early stutter). Steam keeps one per game
    for the same reason."""
    return THUMB_CACHE.parent / "shadercache" / str(gid)


def _per_game_shader_cache_on() -> bool:
    """Settings → Wine & Proton → Shader cache. Off by default: a single
    shared cache stays warm across games, and with a raised
    MESA_SHADER_CACHE_MAX_SIZE nothing gets evicted — per-game folders then
    only add first-launch stutter. On, it's worth it with Mesa's 1 GB default."""
    return bool(get_setting("per_game_shader_cache"))


# ── Winetricks integration ─────────────────────────────────────────────────────
def find_winetricks() -> str:
    """Locate winetricks. Prefers NAGO's managed copy, falls back to system."""
    if WINETRICKS_BIN.exists():
        return str(WINETRICKS_BIN)
    hit = shutil.which("winetricks")
    return hit or ""

def winetricks_install_kind() -> str:
    """Return 'managed', 'system', or '' (not found)."""
    if WINETRICKS_BIN.exists():
        return "managed"
    if shutil.which("winetricks"):
        return "system"
    return ""


def _invalidate_winetricks_version_cache():
    global _winetricks_version_cache
    _winetricks_version_cache = None


_winetricks_version_cache: str | None = None            # None = not yet resolved


def get_winetricks_version() -> str:
    """
    Return a printable version string for the active winetricks install.
    Winetricks encodes its version as YYYYMMDD in the script itself.
    Cached at module level; call _invalidate_winetricks_version_cache() after install/update.
    """
    global _winetricks_version_cache
    if _winetricks_version_cache is not None:
        return _winetricks_version_cache
    binary = find_winetricks()
    if not binary:
        _winetricks_version_cache = ""
        return ""
    try:
        # winetricks stores its version as: WINETRICKS_VERSION=YYYYMMDD[-next]
        # It's near the top of the file so we only read the first 4 KB.
        with open(binary, "r", errors="ignore") as f:
            head = f.read(4096)
        for line in head.splitlines():
            if line.startswith("WINETRICKS_VERSION="):
                ver = line.split("=", 1)[1].strip().strip('"').strip("'")
                _winetricks_version_cache = ver
                return ver
    except Exception as e:
        _NAGOLog.session(f"[warn] get_winetricks_version: {e}")
    _winetricks_version_cache = "installed"
    return _winetricks_version_cache


def _winetricks_response():
    headers = {}
    etag = (read_config("winetricks_etag") or "").strip()
    if etag and WINETRICKS_BIN.exists():
        headers["If-None-Match"] = etag
    resp = _requests().get(WINETRICKS_URL, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp


class WinetricksLatestVersionWorker(_NAGOThread):
    """Compare scripts without writing to the installation or its ETag."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            resp = _winetricks_response()
            if resp.status_code == 304:
                result = "unchanged"
            else:
                match = re.search(rb"""(?m)^WINETRICKS_VERSION=["']?(\d{8}(?:-next)?)["']?\s*$""",
                                  resp.content)
                if not match:
                    raise ValueError("Missing Winetricks version")
                version = match[1].decode()
                if WINETRICKS_BIN.exists():
                    result = ("unchanged" if WINETRICKS_BIN.read_bytes() == resp.content
                              else f"changed:{version}")
                else:
                    # Distro scripts may carry patches. Compare only the version.
                    result = version
        except Exception as exc:
            _NAGOLog.session(f"[warn] Winetricks check: {exc}")
            result = ""
        self.got_version.emit(result)


class WinetricksInstallWorker(_NAGOThread):
    """Downloads the latest winetricks script from upstream into TOOLS_HOME.

    Uses ETag-based conditional requests to skip the download when the server
    copy hasn't changed since the last install. The ETag is stored in config.json
    under 'winetricks_etag' after each successful download.
    """
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)   # emits version string on success
    failed      = pyqtSignal(str)

    def run(self):
        try:
            self.progress.emit("Checking…")
            TOOLS_HOME.mkdir(parents=True, exist_ok=True)

            resp = _winetricks_response()
            if resp.status_code == 304:
                # Server confirms nothing changed — already up to date.
                self.progress.emit("Up to date")
                version = get_winetricks_version() or "installed"
                self.finished_ok.emit(version)
                return

            data = resp.content

            # Parse version from downloaded content before writing.
            version = "installed"
            try:
                for line in resp.text.splitlines()[:60]:
                    if line.startswith("WINETRICKS_VERSION="):
                        version = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
            except Exception as e:
                _NAGOLog.session(f"[warn] WinetricksInstallWorker: failed to parse version from response: {e}")

            tmp = WINETRICKS_BIN.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.chmod(0o755)
            if WINETRICKS_BIN.exists():
                WINETRICKS_BIN.unlink()
            tmp.rename(WINETRICKS_BIN)

            # Persist the new ETag so the next update check can skip the download.
            new_etag = resp.headers.get("etag", "").strip()
            if new_etag:
                merge_save_config({"winetricks_etag": new_etag})

            _invalidate_winetricks_version_cache()
            self.finished_ok.emit(version)
        except Exception as e:
            self.failed.emit(str(e))


# ── Ludusavi integration ────────────────────────────────────────────────────────
def find_ludusavi() -> str:
    """Locate the ludusavi binary. Prefers NAGO's managed copy, falls back to system."""
    if LUDUSAVI_BIN.exists():
        return str(LUDUSAVI_BIN)
    hit = shutil.which("ludusavi")
    return hit or ""

def ludusavi_install_kind() -> str:
    """'managed' if NAGO's own copy is installed, 'system' if one is on PATH, '' if neither."""
    if LUDUSAVI_BIN.exists():
        return "managed"
    if shutil.which("ludusavi"):
        return "system"
    return ""


def _invalidate_ludusavi_version_cache():
    global _ludusavi_version_cache
    _ludusavi_version_cache = None


_ludusavi_version_cache: str | None = None              # None = not yet resolved


def get_ludusavi_version() -> str:
    """
    Return a printable version string for the active ludusavi install.
    For NAGO-managed installs, reads the cached GitHub tag from config.json (no
    process spawn). Falls back to running `ludusavi --version` for system installs.
    Cached at module level; call _invalidate_ludusavi_version_cache() after install/update.
    """
    global _ludusavi_version_cache
    if _ludusavi_version_cache is not None:
        return _ludusavi_version_cache
    if LUDUSAVI_BIN.exists():
        tag = (read_config("ludusavi_version") or "").strip()
        if tag:
            _ludusavi_version_cache = tag
            return _ludusavi_version_cache
        # Managed but no cached tag (older install) — read it off the binary
        # once and keep it as the tag. This ran `ludusavi --version` on the
        # UI thread on every start before.
        ver = _ludusavi_version_from_binary(str(LUDUSAVI_BIN))
        if ver:
            merge_save_config({"ludusavi_version": ver})
        _ludusavi_version_cache = ver or "installed"
        return _ludusavi_version_cache
    # System install on PATH. Remembered per binary path + mtime, so the
    # `--version` spawn (up to 8 s timeout, UI thread) happens once per
    # install/update instead of on every start.
    sys_bin = shutil.which("ludusavi")
    if sys_bin:
        try:
            _key = f"{sys_bin}|{int(os.stat(sys_bin).st_mtime)}"
        except OSError:
            _key = ""
        _memo = read_config("ludusavi_sys_version") or {}
        if _key and isinstance(_memo, dict) and _memo.get("key") == _key and _memo.get("ver"):
            _ludusavi_version_cache = _memo["ver"]
            return _ludusavi_version_cache
        ver = _ludusavi_version_from_binary(sys_bin)
        if ver and _key:
            merge_save_config({"ludusavi_sys_version": {"key": _key, "ver": ver}})
        _ludusavi_version_cache = ver or "installed"
        return _ludusavi_version_cache
    _ludusavi_version_cache = ""
    return _ludusavi_version_cache

def _ludusavi_version_from_binary(binary: str) -> str:
    """Run `ludusavi --version` and parse the version (e.g. 'ludusavi 0.31.0' -> 'v0.31.0')."""
    try:
        out = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=8
        ).stdout.strip()
        # Output is like "ludusavi 0.31.0"; normalize to a leading-v tag for display parity.
        parts = out.split()
        if parts:
            ver = parts[-1]
            return ver if ver.startswith("v") else f"v{ver}"
    except Exception as e:
        _NAGOLog.session(f"[warn] _ludusavi_version_from_binary: {e}")
    return ""


_LUDUSAVI_RELEASES_API = "https://api.github.com/repos/mtkennerly/ludusavi/releases"
# Standalone Linux build, e.g. ludusavi-v0.31.0-linux.tar.gz (a single 'ludusavi' binary)
_LUDUSAVI_LINUX_RE     = re.compile(r"^ludusavi-v.+-linux\.tar\.gz$")


_COMET_RELEASES_API = "https://api.github.com/repos/imLinguin/comet/releases"


def _comet_asset_name() -> str:
    """Release asset for this machine's architecture.

    comet ships bare binaries (no archive) named comet-<arch>-unknown-linux-gnu.
    Verified against the v0.3.2 release asset list. Falls back to x86_64 for
    unrecognised machines rather than guessing wrong and failing to match.
    """
    mach = (platform.machine() or "").lower()
    if mach in ("aarch64", "arm64"):
        return "comet-aarch64-unknown-linux-gnu"
    return "comet-x86_64-unknown-linux-gnu"


_comet_version_cache = None


def _invalidate_comet_version_cache():
    global _comet_version_cache
    _comet_version_cache = None


def get_comet_version() -> str:
    """Installed comet version, or '' when not installed. Cached at module level;
    call _invalidate_comet_version_cache() after install/update."""
    global _comet_version_cache
    if _comet_version_cache is not None:
        return _comet_version_cache
    if not COMET_BIN.exists():
        _comet_version_cache = ""
        return _comet_version_cache
    tag = (read_config("comet_version") or "").strip()
    if tag:
        _comet_version_cache = tag
        return _comet_version_cache
    _comet_version_cache = "installed"
    return _comet_version_cache


class CometInstallWorker(_NAGOThread):
    """Downloads the prebuilt comet binary from GitHub releases.

    Unlike ludusavi the asset is a bare executable, not a tar.gz, so there is no
    extraction step — the stream is written straight to COMET_BIN and chmod'd.
    """
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed      = pyqtSignal(str)

    def run(self):
        try:
            self.progress.emit("Checking…")
            r = _requests().get(
                _COMET_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 15},
                timeout=15,
            )
            r.raise_for_status()
            releases = r.json()
            if not isinstance(releases, list) or not releases:
                self.failed.emit("No releases returned from GitHub.")
                return

            want = _comet_asset_name()
            asset_url = asset_digest = tag = None
            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    if a.get("name", "") == want:
                        asset_url    = a.get("browser_download_url")
                        asset_digest = a.get("digest", "")
                        tag          = rel.get("tag_name", "unknown")
                        break
                if asset_url:
                    break

            if not asset_url:
                self.failed.emit(
                    f"No release contains {want}.\n\n"
                    "The upstream asset naming may have changed."
                )
                return

            if COMET_BIN.exists() and tag:
                current = (read_config("comet_version") or "").strip()
                if current.lstrip("v") == tag.lstrip("v"):
                    self.progress.emit("Up to date")
                    self.finished_ok.emit(tag)
                    return

            COMET_HOME.mkdir(parents=True, exist_ok=True)
            tmp_path = COMET_HOME / "comet-download.tmp"
            self.progress.emit("Downloading…")
            with _requests().get(asset_url, stream=True, timeout=180) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                done  = 0
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            self.progress.emit(
                                f"Downloading {(done * 100) // total}%")

            if asset_digest and ":" in asset_digest:
                self.progress.emit("Verifying…")
                algo, expected = asset_digest.split(":", 1)
                expected = expected.strip().lower()
                if algo.lower() in ("sha256", "sha512", "sha1"):
                    h = hashlib.new(algo.lower())
                    with open(tmp_path, "rb") as f:
                        for chunk in iter(lambda: f.read(64 * 1024), b""):
                            h.update(chunk)
                    actual = h.hexdigest()
                    if expected and expected != actual:
                        tmp_path.unlink(missing_ok=True)
                        self.failed.emit(
                            "Checksum mismatch — the download may be corrupted.\n"
                            f"Expected ({algo}): {expected[:32]}…\nActual:   {actual[:32]}…"
                        )
                        return

            if COMET_BIN.exists():
                COMET_BIN.unlink()
            tmp_path.replace(COMET_BIN)
            COMET_BIN.chmod(0o755)
            merge_save_config({"comet_version": tag})
            _invalidate_comet_version_cache()
            self.finished_ok.emit(tag)
        except Exception as e:
            self.failed.emit(str(e))


class CometLatestVersionWorker(_NAGOThread):
    """Latest comet release tag."""
    got_version = pyqtSignal(str)

    def run(self):
        try:
            r = _requests().get(
                _COMET_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 15},
                timeout=10,
            )
            r.raise_for_status()
            want = _comet_asset_name()
            for rel in (r.json() or []):
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    if a.get("name", "") == want:
                        self.got_version.emit(rel.get("tag_name", ""))
                        return
            self.got_version.emit("")
        except Exception:
            self.got_version.emit("")


class GOGLoginWorker(_NAGOThread):
    """Exchanges an authorization code for tokens off the GUI thread.

    The exchange is a blocking HTTP GET; running it inline froze the Settings
    page for the duration. Mirrors the other install workers' signal shape.
    """
    finished_ok = pyqtSignal()
    failed      = pyqtSignal(str)

    def __init__(self, code: str, parent=None):
        super().__init__(parent)
        self._code = code

    def run(self):
        try:
            gog_login(self._code)
            self.finished_ok.emit()
        except GOGAuthError as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(str(e))


class LudusaviInstallWorker(_NAGOThread):
    """
    Downloads the prebuilt standalone Linux ludusavi binary from GitHub releases.
    The asset is ludusavi-v<ver>-linux.tar.gz containing a single 'ludusavi' binary.
    Version check happens here (only fired by the Install/Update button), never on
    Settings open.
    """
    progress    = pyqtSignal(str)   # status text
    finished_ok = pyqtSignal(str)   # version tag on success
    failed      = pyqtSignal(str)   # error message

    def run(self):
        try:
            self.progress.emit("Checking…")
            r = _requests().get(
                _LUDUSAVI_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 15},
                timeout=15,
            )
            r.raise_for_status()
            releases = r.json()
            if not isinstance(releases, list) or not releases:
                self.failed.emit("No releases returned from GitHub.")
                return

            asset_url    = None
            asset_digest = None
            tag          = None
            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    if _LUDUSAVI_LINUX_RE.match(a.get("name", "")):
                        asset_url    = a.get("browser_download_url")
                        asset_digest = a.get("digest", "")
                        tag          = rel.get("tag_name", "unknown")
                        break
                if asset_url:
                    break

            if not asset_url:
                self.failed.emit(
                    "No release contains a downloadable Linux ludusavi build.\n\n"
                    "The upstream distribution format may have changed. You can "
                    "install ludusavi via your distro's package manager instead."
                )
                return

            # Skip download if the installed version already matches latest.
            if LUDUSAVI_BIN.exists() and tag:
                current = (read_config("ludusavi_version") or "").strip()
                if current.lstrip("v") == tag.lstrip("v"):
                    self.progress.emit("Up to date")
                    self.finished_ok.emit(tag)
                    return

            LUDUSAVI_HOME.mkdir(parents=True, exist_ok=True)
            tmp_path = LUDUSAVI_HOME / "ludusavi-download.tmp"
            asset_name = asset_url.rsplit("/", 1)[-1]
            self.progress.emit("Downloading…")
            with _requests().get(asset_url, stream=True, timeout=120) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                done  = 0
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            pct = (done * 100) // total
                            self.progress.emit(f"Downloading {pct}%")

            # Verify checksum if GitHub returned one (e.g. "sha256:abc…")
            if asset_digest and ":" in asset_digest:
                self.progress.emit("Verifying…")
                algo, expected = asset_digest.split(":", 1)
                expected = expected.strip().lower()
                if algo.lower() in ("sha256", "sha512", "sha1"):
                    h = hashlib.new(algo.lower())
                    with open(tmp_path, "rb") as f:
                        for chunk in iter(lambda: f.read(64 * 1024), b""):
                            h.update(chunk)
                    actual = h.hexdigest()
                    if expected and expected != actual:
                        tmp_path.unlink(missing_ok=True)
                        self.failed.emit(
                            "Checksum mismatch — the download may be corrupted.\n"
                            f"Expected ({algo}): {expected[:32]}…\nActual:   {actual[:32]}…"
                        )
                        return

            # Extract the 'ludusavi' binary from the tar.gz
            self.progress.emit("Extracting…")
            with tarfile.open(tmp_path, "r:gz") as tf:
                target_member = None
                for m in tf.getmembers():
                    if m.isfile() and Path(m.name).name == "ludusavi":
                        target_member = m
                        break
                if target_member is None:
                    tmp_path.unlink(missing_ok=True)
                    self.failed.emit(
                        f"Archive {asset_name} did not contain a 'ludusavi' binary."
                    )
                    return
                extracted_io = tf.extractfile(target_member)
                if extracted_io is None:
                    tmp_path.unlink(missing_ok=True)
                    self.failed.emit("Could not read ludusavi from the archive.")
                    return
                # Atomic swap — see UmuInstallWorker.
                _new_bin = LUDUSAVI_BIN.with_name(LUDUSAVI_BIN.name + ".new")
                with open(_new_bin, "wb") as out:
                    shutil.copyfileobj(extracted_io, out)
                _new_bin.chmod(0o755)
                os.replace(_new_bin, LUDUSAVI_BIN)
            tmp_path.unlink(missing_ok=True)

            LUDUSAVI_BIN.chmod(0o755)
            merge_save_config({"ludusavi_version": tag})
            _invalidate_ludusavi_version_cache()
            self.finished_ok.emit(tag)
        except Exception as e:
            for _junk in (LUDUSAVI_HOME / "ludusavi-download.tmp",
                          LUDUSAVI_BIN.with_name(LUDUSAVI_BIN.name + ".new")):
                try:
                    _junk.unlink(missing_ok=True)
                except OSError:
                    pass
            self.failed.emit(str(e))


class LudusaviLatestVersionWorker(_NAGOThread):
    """Fetches the latest ludusavi release tag from GitHub."""
    got_version = pyqtSignal(str)  # tag string, or '' on failure

    def run(self):
        try:
            r = _requests().get(
                _LUDUSAVI_RELEASES_API,
                headers={"Accept": "application/vnd.github+json"},
                params={"per_page": 15},
                timeout=10,
            )
            r.raise_for_status()
            releases = r.json() or []
            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                for a in rel.get("assets", []):
                    if _LUDUSAVI_LINUX_RE.match(a.get("name", "")):
                        self.got_version.emit(rel.get("tag_name", ""))
                        return
            self.got_version.emit("")
        except Exception as e:
            _NAGOLog.session(f"[warn] LudusaviLatestVersionWorker: {e}")
            self.got_version.emit("")


class LudusaviManifestUpdateWorker(_NAGOThread):
    """
    Refresh the ludusavi primary manifest (manifest.yaml — the game-save
    database, ~19,000 entries from PCGamingWiki). Separate from the binary
    update: the binary is the program, the manifest is its data, and they
    update on entirely different cadences and sources.

    Runs `ludusavi manifest update` with the bare binary + config.
    We read only the exit code, so no --api/JSON is needed (and --api is a
    global flag that must precede the subcommand, not follow it).
    Ludusavi throttles the actual download to once per 24h internally and uses
    an ETag conditional request, so repeat clicks won't re-download — within
    the window it reports success without fetching, which is the desired no-op.
    """
    progress    = pyqtSignal(str)
    finished_ok = pyqtSignal(str)   # short status, e.g. "Updated"
    failed      = pyqtSignal(str)

    def run(self):
        try:
            bin_path = LUDUSAVI_BIN if LUDUSAVI_BIN.exists() else None
            if bin_path is None:
                sys_bin = shutil.which("ludusavi")
                if not sys_bin:
                    self.failed.emit("Ludusavi is not installed.")
                    return
                bin_path = sys_bin
            self.progress.emit("Updating…")
            cmd = [
                str(bin_path), "--config", str(LUDUSAVI_CONFIG_DIR),
                "manifest", "update",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            # Exit code 0 means the manifest is current (whether or not a
            # download occurred — ludusavi's ETag check + 24h throttle decide).
            if proc.returncode == 0:
                self.finished_ok.emit("Updated")
                return
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip() or out or f"exit code {proc.returncode}"
            self.failed.emit(err)
        except subprocess.TimeoutExpired:
            self.failed.emit("Manifest update timed out.")
        except Exception as e:
            self.failed.emit(str(e))
