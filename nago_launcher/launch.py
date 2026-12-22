"""Launch logging, launch-prep and upscaler workers, window matching, prefix stats."""

from contextlib import closing
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QFileSystemWatcher, QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from .db import db_con
from .config import get_setting
from .common import (
    _human_size, ART_PATH, build_display, CFG_PATH, DB_PATH, NAGO_HOME,
    PREFIXES_PATH, VERSION, XDG_DATA,
)
from .logs import _NAGOLog, log_command, log_env
from .gog import comet_port_in_use, COMET_BIN, gog_refresh_due, gog_tokens, spawn_comet, UMU_DEFAULT_SENTINEL
from .prefix import find_umu_run, get_prefixes_root, get_umu_version
from .prefix_paths import PENDING, has_wine_layout, prefix_directories
from .display import (
    gamescope_hdr_cached, _gamescope_resolution, _gamescope_supports_hdr, _hdr_commands,
    _hdr_connector_states, _hdr_tool_choice, invalidate_display_probe,
)
from .proton_features import reads_gstreamer
from .threads import _NAGOThread
from .tools import local_proton_build
from .wine_reg import _wine_procs_by_prefix


def _log_session_info(config: dict):
    """Write verbose NAGO session info to the log at startup."""
    from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR
    _NAGOLog.session("=" * 64)
    _NAGOLog.session(f"NAGO Launcher  build {build_display()}  /  version {VERSION}")
    _NAGOLog.session(f"Python         {sys.version}")
    _NAGOLog.session(f"Qt             {QT_VERSION_STR}  (PyQt6 {PYQT_VERSION_STR})")
    _NAGOLog.session(f"Platform       {platform.system()} {platform.release()} "
                     f"({platform.machine()})")
    _NAGOLog.session("-" * 64)
    _NAGOLog.session(f"Config path    {CFG_PATH}")
    _NAGOLog.session(f"DB path        {DB_PATH}")
    _NAGOLog.session(f"Art path       {ART_PATH}")
    _NAGOLog.session(f"Prefixes path  {get_setting('prefixes_path', config) or PREFIXES_PATH}")
    _NAGOLog.session(f"Logs path      {NAGO_HOME / 'logs'}")
    _NAGOLog.session("-" * 64)
    # Proton
    default_proton = get_setting("default_proton", config)
    if default_proton:
        pver = _proton_version_str(default_proton)
        _NAGOLog.session(f"Default Proton {default_proton}")
        _NAGOLog.session(f"Proton version {pver or '(could not determine)'}")
    else:
        _NAGOLog.session("Default Proton (not set)")
    # umu
    umu_path = find_umu_run() or "(not found)"
    umu_ver  = get_umu_version() or "(unknown)"
    _NAGOLog.session(f"umu-run path   {umu_path}")
    _NAGOLog.session(f"umu version    {umu_ver}")
    _NAGOLog.session(f"umu always-on for Proton")
    _NAGOLog.session("-" * 64)
    # Screen
    screen = QApplication.primaryScreen()
    if screen:
        geo = screen.geometry()
        dpr = screen.devicePixelRatio()
        _NAGOLog.session(f"Screen         {geo.width()}×{geo.height()} logical  /  DPR={dpr}")
    _NAGOLog.session(f"Accent color   {get_setting('accent_color', config)}")
    _NAGOLog.session(f"Card width     {get_setting('card_width', config)}px")
    _NAGOLog.session("=" * 64)


def _proton_version_str(proton_path: str) -> str:
    """Try to read the Proton version from a proton_path executable.
    proton_path points to the 'proton' executable inside the Proton directory,
    so all lookups use .parent to get the containing directory."""
    if not proton_path:
        return ""
    # Auto-managed selections have no real path — report them by name.
    if proton_path == UMU_DEFAULT_SENTINEL:
        return "UMU-Proton (auto)"
    if proton_path == "GE-Proton":
        return "GE-Proton (auto)"
    try:
        proton_dir = Path(proton_path).parent
        ver_file = proton_dir / "version"
        if ver_file.exists():
            return ver_file.read_text().strip().split()[-1]
        # Some Proton builds put it in files/version
        ver_file2 = proton_dir / "files" / "version"
        if ver_file2.exists():
            return ver_file2.read_text().strip().split()[-1]
        # Fall back to directory name
        return proton_dir.name
    except Exception:
        return Path(proton_path).parent.name


# umu prints its resolved Proton as it starts up, e.g.:
#   INFO: Using UMU-Latest
#   INFO: Running 'UMU-Proton-10.0-4' using runtime 'sniper'
# We read those back from the per-game log after the run to report the EXACT
# build umu chose for the auto options (where NAGO never set a PROTONPATH and so
# can't know the path pre-launch).
_UMU_CHANNEL_RE = re.compile(r"INFO:\s*Using\s+(.+?)\s*$")
_UMU_BUILD_RE   = re.compile(r"INFO:\s*Running\s+'([^']+)'\s+using\s+runtime")


def _resolve_proton_from_umu_log(log_path: Path) -> tuple[str, str]:
    """Parse a per-game launch log for umu's resolved Proton build and channel.

    Returns (build, channel) — e.g. ("UMU-Proton-10.0-4", "UMU-Latest").
    Either field may be "" if the corresponding line isn't present (game failed
    to start before umu logged, killed instantly, or a future umu changes the
    format). Fails safe: an unparseable log yields ("", "").
    """
    build = ""
    channel = ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not channel:
                    m = _UMU_CHANNEL_RE.search(line)
                    if m:
                        channel = m.group(1).strip()
                if not build:
                    m = _UMU_BUILD_RE.search(line)
                    if m:
                        build = m.group(1).strip()
                if build and channel:
                    break
    except Exception:
        pass
    return build, channel


def _find_proton_install_dir(channel: str, build: str) -> str:
    """Locate the on-disk directory of the Proton umu resolved to.

    Looks at real directories only — never guesses. Checks, in order:
      • umu's managed channel dir   (~/.local/share/umu/<channel>, e.g. UMU-Latest)
      • compatibilitytools.d dirs   (named <channel> or <build>)
    Returns the resolved (symlinks followed) absolute path, or "" if nothing on
    disk matches — in which case the caller reports the build name alone.
    """
    candidates = []
    umu_data = XDG_DATA / "umu"
    for name in (channel, build):
        if name:
            # umu keeps its managed builds under compatibilitytools/ (e.g.
            # UMU-Latest); older/other layouts put them directly under umu/.
            candidates.append(umu_data / "compatibilitytools" / name)
            candidates.append(umu_data / name)
    compat_roots = [
        Path.home() / ".steam" / "root" / "compatibilitytools.d",
        XDG_DATA / "Steam" / "compatibilitytools.d",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" /
            "data" / "Steam" / "compatibilitytools.d",
    ]
    for root in compat_roots:
        for name in (build, channel):
            if name:
                candidates.append(root / name)
    for c in candidates:
        try:
            if c.exists():
                return os.path.realpath(c)
        except Exception:
            continue
    return ""


def _log_launch(game: dict, cmd: list, env_diff: dict, prefix_path: str,
                umu_path: str, umu_fix: str, proton_path: str,
                gamescope_active: bool = False,
                gamescope_hdr_ok: bool = False,
                gamescope_res: tuple | None = None,
                hdr_tool: str = "",
                hdr_capable: list[str] | None = None,
                share_paths: str = "",
                prep_secs: "float | None" = None,
                hdr_switched: "list[str] | None" = None,
                hdr_already_on: "list[str] | None" = None):
    """Write a verbose launch record. Called just before exec.

    Lines already in the launch buffer (phase 2 clears it when it starts) are
    this launch's pre-record notes; they're kept and re-written at the end
    under 'Pre-launch notes'. prep_secs: Play click → this point, i.e. how
    long NAGO itself took before handing off to the runner."""
    _pre_notes = [ln for ln in (_NAGOLog._launch_lines or [])]
    _NAGOLog.clear_launch()
    gt = game.get("game_type", "?")
    _NAGOLog.launch("=" * 64)
    _NAGOLog.launch(f"LAUNCH  {game.get('name', '?')}  (id={game.get('id', '?')})")
    _NAGOLog.launch(f"Type           {gt}")
    _NAGOLog.launch("-" * 64)
    # Executable
    _NAGOLog.launch(f"Executable     {game.get('exe_path', '(none)')}")
    _NAGOLog.launch(f"Full command    {log_command(cmd)}")
    _NAGOLog.launch("-" * 64)
    # Proton / Wine
    if umu_path and proton_path:
        pver = _proton_version_str(proton_path)
        # The two auto options carry an internal marker, not a real path. umu
        # resolves (and may download) the actual build at runtime, so we can't
        # know the path here — print a readable description instead of the marker.
        # The exact resolved build + path is appended to the EXIT block, read
        # back from umu's own output once the game has started.
        if proton_path == UMU_DEFAULT_SENTINEL:
            _NAGOLog.launch("Proton path    (umu default — UMU-Proton, resolved at launch)")
        elif proton_path == "GE-Proton":
            _NAGOLog.launch("Proton path    (GE-Proton auto — resolved at launch)")
        else:
            _NAGOLog.launch(f"Proton path    {proton_path}")
        _NAGOLog.launch(f"Proton version {pver or '(could not determine)'}")
        # Readable summary above the raw env diff below — the diff alone would
        # bury fsync as one extra alphabetized line among everything
        # else, and ntsync now carries two vars in opposite polarity (see the
        # injection comment in _launch_game), which isn't obvious to eyeball
        # from raw 0/1 values without re-deriving which var means what.
        _sync_f = "off" if game.get("no_fsync")  else "on"
        _sync_n = "off" if game.get("no_ntsync") else "on"
        _NAGOLog.launch(f"Sync           fsync={_sync_f}  ntsync={_sync_n}")
    # Prefix
    if prefix_path:
        _NAGOLog.launch(f"Prefix path    {prefix_path}")
        pf_exists = Path(prefix_path).exists()
        _NAGOLog.launch(f"Prefix exists  {pf_exists}")
    # Sandbox share paths — see _filesystem_share_root for why this exists:
    # without it, paths outside $HOME (a second drive/mount) can read as
    # silently missing inside umu's pressure-vessel sandbox even though
    # they're really there. Only printed when non-empty so unaffected
    # launches (everything under $HOME) don't get a noise line.
    if share_paths:
        _NAGOLog.launch(f"Share paths    {share_paths}  (outside $HOME, exposed to sandbox)")
    # umu
    if umu_path:
        _NAGOLog.launch("-" * 64)
        _NAGOLog.launch(f"umu-run path   {umu_path or '(not found)'}")
        umu_ver = get_umu_version() or "(unknown)"
        _NAGOLog.launch(f"umu version    {umu_ver}")
        _NAGOLog.launch(f"umu GameID     {game.get('umu_gameid') or '(auto)'}")
        _NAGOLog.launch(f"umu store      {game.get('umu_store') or '(none)'}")
        _NAGOLog.launch(f"Protonfix      {umu_fix or '(none applied)'}")
    # Japanese locale
    if game.get("vn_jp_locale"):
        _NAGOLog.launch("-" * 64)
        _NAGOLog.launch("Japanese locale  ON  (LANG=ja_JP.UTF-8  HOST_LC_ALL=ja_JP.UTF-8)")
    # Use the actual runner, including NW.js and Windows executable fallbacks.
    _vdm = game.get("video_decode_mode", "default") or "default"
    if _vdm != "default":
        _NAGOLog.launch("-" * 64)
        if (_vdm == "winegstreamer" and umu_path
                and reads_gstreamer(local_proton_build(proton_path)) is False):
            _NAGOLog.launch(f"Video decode     {_vdm}  "
                            "(no effect — this Proton build has no GStreamer switch)")
        elif _vdm == "winegstreamer" and umu_path:
            _NAGOLog.launch(f"Video decode     {_vdm}  (PROTON_MEDIA_FORCE_GST=1)")
        elif _vdm == "winegstreamer":
            _NAGOLog.launch(f"Video decode     {_vdm}  "
                            "(not applied — requires Proton)")
        else:
            _NAGOLog.launch(f"Video decode     {_vdm}  (default winedmo backend)")
    # Pre/post hooks + gamescope
    if game.get("gamescope_enabled"):
        if gamescope_active:
            # Only claim --hdr-enabled when it was actually appended (requires
            # gamescope v3.13+). DXVK_HDR=1 may or may not be set depending on
            # the selected runner.
            if gamescope_hdr_ok:
                _gs_note = "  + --hdr-enabled"
                if umu_path:
                    _gs_note += "  DXVK_HDR=1"
            else:
                _gs_note = ""
            _NAGOLog.launch("-" * 64)
            _gs_res_str = (f"{gamescope_res[0]}x{gamescope_res[1]}@{gamescope_res[2]}Hz"
                           if gamescope_res else "(resolution unavailable)")
            _NAGOLog.launch(f"Gamescope        on  ({_gs_res_str}{_gs_note})")
        else:
            # `_gamescope_active` is False for three reasons. Report the actual
            # one instead of always blaming the binary — Steam games and the
            # AI-upscale conflict both produce the same surface symptom.
            if game.get("game_type") == "steam":
                _gs_reason = "not applied to Steam-type games"
            elif not shutil.which("gamescope"):
                _gs_reason = "binary not found on PATH"
            elif game.get("upscale_enabled"):
                _gs_reason = "conflicts with AI upscaling (forced off)"
            else:
                _gs_reason = "skipped"
            _NAGOLog.launch("-" * 64)
            _NAGOLog.launch(f"Gamescope        SKIPPED — {_gs_reason}")
    # HDR — mirror the gamescope reporting so the user can confirm in the log
    # whether HDR actually fired or got skipped (silent skip before now).
    # State is precomputed in _launch_game and passed in — re-running the
    # detection here would mean a second subprocess call per HDR-enabled launch.
    if game.get("hdr_enabled"):
        _NAGOLog.launch("-" * 64)
        if game.get("upscale_enabled"):
            _NAGOLog.launch("HDR              SKIPPED — conflicts with AI upscaling (forced off)")
        elif not hdr_tool:
            _NAGOLog.launch("HDR              SKIPPED — no compatible tool (need kscreen-doctor or gdctl)")
        elif not hdr_capable:
            _NAGOLog.launch("HDR              SKIPPED — no HDR-capable monitors detected")
        else:
            # hdr_switched / hdr_already_on: which monitors this launch turned
            # on (and will turn off again) vs. ones already in HDR before the
            # launch, which are left alone at both ends.
            _sw = list(hdr_switched if hdr_switched is not None else hdr_capable)
            _on = list(hdr_already_on or [])
            if _sw:
                _NAGOLog.launch(f"HDR              requested (tool={hdr_tool}, targets={', '.join(_sw)})")
            else:
                _NAGOLog.launch(f"HDR              on  (tool={hdr_tool}) — every monitor was "
                                f"already in HDR, nothing to switch or restore")
            if _on and _sw:
                _NAGOLog.launch(f"                 already on: {', '.join(_on)} (left as is)")
            elif _on:
                _NAGOLog.launch(f"                 monitors: {', '.join(_on)}")
            if game.get("game_type") == "steam":
                _NAGOLog.launch("                 Steam: monitor only — the game's own HDR "
                                "output comes from its Steam launch options")
    if game.get("pre_launch_cmd"):
        _NAGOLog.launch("-" * 64)
        _NAGOLog.launch("Pre-launch cmd configured")
    if game.get("post_exit_cmd"):
        _NAGOLog.launch("Post-exit cmd  configured")
    # Env diff
    _NAGOLog.launch("-" * 64)
    if env_diff:
        _NAGOLog.launch("Env overrides  (NAGO-set, diff from system):")
        for k, v in sorted(env_diff.items()):
            _NAGOLog.launch(f"  {log_env(k, v)}")
    else:
        _NAGOLog.launch("Env overrides  (none)")
    if _pre_notes or prep_secs is not None:
        _NAGOLog.launch("-" * 64)
    if prep_secs is not None:
        _NAGOLog.launch(f"NAGO prep      {prep_secs:.3f}s from Play click to launch plan ready")
    if _pre_notes:
        _NAGOLog.launch("Pre-launch notes:")
        for _ln in _pre_notes:
            _NAGOLog._launch_lines.append("  " + _ln)
    _NAGOLog.launch("=" * 64)


_XPROP_STR_RE = re.compile(r'^(_NET_WM_NAME|WM_NAME)\([^)]*\)\s*=\s*"(.*)"\s*$')
_XPROP_PID_RE = re.compile(r'^_NET_WM_PID\([^)]*\)\s*=\s*(\d+)')

# Words that say nothing about which game a window belongs to.
_TITLE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "edition", "game", "version",
})


def _x11_client_windows(xprop_bin: str) -> list[str]:
    """Managed top-level X11 windows (XWayland included), oldest mapped
    first — _NET_CLIENT_LIST from the root window. [] on any failure."""
    try:
        r = subprocess.run([xprop_bin, "-root", "_NET_CLIENT_LIST"],
                           capture_output=True, text=True, timeout=3)
    except Exception:
        return []
    return re.findall(r"0x[0-9a-fA-F]+", r.stdout)


def _x11_window_info(xprop_bin: str, wid: str) -> tuple:
    """(pid or None, title) for one window, in a single xprop call.

    The title prefers _NET_WM_NAME (UTF-8, what Wine and modern toolkits
    set) over WM_NAME, which is Latin-1/compound text and can't carry e.g. a
    Japanese title faithfully. xprop's \\" and \\\\ escapes are undone."""
    try:
        r = subprocess.run([xprop_bin, "-id", wid, "_NET_WM_PID",
                            "_NET_WM_NAME", "WM_NAME"],
                           capture_output=True, text=True, timeout=3,
                           encoding="utf-8", errors="replace")
    except Exception:
        return None, ""
    pid, names = None, {}
    for line in r.stdout.splitlines():
        m = _XPROP_PID_RE.match(line)
        if m:
            pid = int(m.group(1))
            continue
        m = _XPROP_STR_RE.match(line)
        if m:
            names[m.group(1)] = (m.group(2).replace('\\"', '"')
                                 .replace("\\\\", "\\"))
    return pid, names.get("_NET_WM_NAME") or names.get("WM_NAME") or ""


def _proc_descendants(root_pid: int) -> set:
    """root_pid and every process below it, from one /proc pass. Covers a
    native game that forks, and Proton games while their tree stays intact
    (Wine processes that get re-parented are found by prefix instead)."""
    children: dict = {}
    try:
        for d in Path("/proc").iterdir():
            if not d.name.isdigit():
                continue
            try:
                stat = (d / "stat").read_text()
                # Field 4 (ppid) sits after the ')' closing the comm field,
                # which itself may contain spaces or parentheses.
                ppid = int(stat.rsplit(")", 1)[1].split()[1])
            except Exception:
                continue
            children.setdefault(ppid, []).append(int(d.name))
    except Exception:
        return {root_pid}
    out, todo = set(), [root_pid]
    while todo:
        p = todo.pop()
        if p in out:
            continue
        out.add(p)
        todo.extend(children.get(p, ()))
    return out


def _match_window_title(game_name: str, titles: list) -> str:
    """Best title for a game by whole-word overlap with its NAGO name. The
    fallback when no window could be tied to the game's processes.

    Whole words only ("the" no longer hits "other"), filler words ignored,
    and the winner must cover at least half the name's words and beat every
    other window outright — a tie means NAGO can't tell, so nothing is
    returned rather than a guess. '' when nothing qualifies."""
    name_words = {w for w in re.findall(r"\w+", game_name.lower())
                  if len(w) > 1 and w not in _TITLE_STOPWORDS}
    if not name_words:
        return ""
    need = max(1, (len(name_words) + 1) // 2)
    scored = []
    for t in titles:
        if t:
            scored.append((len(name_words & set(re.findall(r"\w+", t.lower()))), t))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < need:
        return ""
    if len(scored) > 1 and scored[1][0] == scored[0][0] and scored[1][1] != scored[0][1]:
        return ""
    return scored[0][1]


# ── Upscaler launch worker ─────────────────────────────────────────────────────
def _run_hook(cmd: str, timeout: float) -> None:
    """Run the user's shell command and wait. On a timeout stop everything it
    started, not only the shell. Raises like subprocess.run(check=True)."""
    proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL,
                            start_new_session=True)     # output → Terminal tab
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise
    if code:
        raise subprocess.CalledProcessError(code, cmd)


class _LaunchPrepWorker(_NAGOThread):
    """Phase-1 launch preparation, off the UI thread.

    Runs every blocking pre-launch step that previously ran inline in
    _launch_game on the Qt main thread: HDR tool probes (3s + 3s timeouts),
    the HDR enable subprocess (15s), the user pre-launch command (30s), and
    the gamescope probes (3s + 3s) — worst case ~57s of accumulated timeouts
    that would freeze the whole UI if a tool hung. Results are handed to
    _launch_game_phase2 on the main thread, which does everything
    Qt-touching (Popen, card state, dialogs, DB writes).

    Fail-soft throughout, matching the original inline behaviour: prep
    errors are logged and surfaced as status messages, never block launch.
    """
    ready = pyqtSignal(dict)

    def __init__(self, game: dict, config: "dict | None" = None, parent=None):
        super().__init__(parent)
        self._game = game
        # A snapshot, not the live dict: prep must not read config while the
        # main thread might be saving Settings.
        self._config = dict(config or {})
        self.launcher_opening = None    # (name, ready), see lifecycle/auto_open.py

    def run(self):
        game = self._game
        prep: dict = {
            "game": game, "warnings": [],
            "hdr_will_fire": False, "hdr_tool_used": "",
            "hdr_capable": [], "hdr_post_cmd": "",
            "hdr_switched": [], "hdr_already_on": [],
            "gamescope_active": False, "gamescope_res": None,
            "gamescope_hdr_ok": False,
            "comet_ran": False, "comet_proc": None, "comet_warn": "",
        }
        start = time.monotonic()
        pool = None

        def warn(message):
            prep["warnings"].append(message)
            _NAGOLog.launch(f"[warn] {message}")

        try:
            if self.launcher_opening:
                name, ready = self.launcher_opening
                while not ready() and not self.isInterruptionRequested():
                    time.sleep(0.1)
                _NAGOLog.launch(f"launcher       waited {time.monotonic() - start:.1f} s for {name} to open")
                start = time.monotonic()
            # HDR launch state — computed once, used by the enable, the
            # restore and the launch log. hdr_monitor is NOT required: the
            # column is legacy (always "*", ignored by _hdr_commands).
            # Steam is included: the HDR switch is display-side and works the
            # same whether NAGO owns the process or hands off to steam://.
            # What NAGO can't do for Steam is set PROTON_ENABLE_HDR/DXVK_HDR
            # in the game's env — that stays the Launch Options generator's
            # job. So this switches the MONITOR into HDR; the pasted line
            # makes the GAME output HDR.
            _hdr_will_fire = (bool(game.get("hdr_enabled"))
                              and not bool(game.get("upscale_enabled")))
            prep["hdr_will_fire"] = _hdr_will_fire
            _gamescope_active = (
                bool(game.get("gamescope_enabled", 0))
                and not bool(game.get("upscale_enabled"))
                and game["game_type"] != "steam"
                and bool(shutil.which("gamescope"))
            )
            prep["gamescope_active"] = _gamescope_active
            pre_cmd = (game.get("pre_launch_cmd") or "").strip()
            comet = game.get("use_comet") and game.get("game_type") == "gog"
            # Only independent probes overlap. Keep the two display reads
            # together (shared cache), and never get ahead of a user hook
            # that could change the GOG login. No pool on ordinary launches.
            need_hdr = _gamescope_active and _hdr_will_fire
            probe_hdr = need_hdr and not gamescope_hdr_cached()
            probe_login = (comet and not pre_cmd and (_gamescope_active or _hdr_will_fire)
                           and COMET_BIN.exists() and (get_setting("comet_username", self._config) or "").strip()
                           and gog_refresh_due() and not comet_port_in_use())
            hdr_future = login_future = None
            if probe_hdr or probe_login:
                from concurrent.futures import ThreadPoolExecutor
                try:
                    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="nago-prep")
                    if probe_hdr:
                        hdr_future = pool.submit(_gamescope_supports_hdr)
                    if probe_login:
                        login_future = pool.submit(gog_tokens)
                except RuntimeError as e:
                    # Thread limits should only cost us the overlap, never
                    # skip the display switch or the user's pre-launch hook.
                    _NAGOLog.launch(f"[warn] parallel launch probes unavailable: {e}")

            _hdr_states: dict = {}
            try:
                if _hdr_will_fire:
                    _use_ksd, _use_gdct = _hdr_tool_choice()
                    prep["hdr_tool_used"] = ("kscreen-doctor" if _use_ksd
                                             else "gdctl" if _use_gdct else "")
                    if prep["hdr_tool_used"]:
                        _hdr_states = _hdr_connector_states()
                        prep["hdr_capable"] = list(_hdr_states)
                        prep["hdr_already_on"] = [c for c, st in _hdr_states.items() if st.get("hdr")]
                        prep["hdr_switched"] = [c for c, st in _hdr_states.items() if not st.get("hdr")]

                # Gamescope probes BEFORE the HDR switch: they read the same
                # kscreen-doctor/gdctl output the HDR probe just cached (one
                # display query per launch instead of two), and they never see
                # the display mid-modeset. Excluded with AI upscaling — the two
                # can't stack, and the Edit dialog keeps the gamescope tick saved
                # while upscaling greys it out, so the DB can hold both flags.
                if _gamescope_active:
                    prep["gamescope_res"] = _gamescope_resolution()
                    if need_hdr:
                        prep["gamescope_hdr_ok"] = (hdr_future.result() if hdr_future is not None
                                                    else _gamescope_supports_hdr())
            except Exception as exc:
                # A failed optional probe must not skip the user's hook.
                warn(f"Display probe failed ({type(exc).__name__})")
            probes_done = time.monotonic()

            # HDR enable — its own subprocess BEFORE the user pre_cmd so
            # neither command can block the other. The restore command is
            # stored in prep before the enable runs, so a timeout or crash
            # past this point still knows how to put the display back.
            if _hdr_states and not self.isInterruptionRequested():
                _hdr_pre, _hdr_post_cmd = _hdr_commands(
                    game.get("hdr_monitor") or "*", states=_hdr_states)
                prep["hdr_post_cmd"] = _hdr_post_cmd
                if _hdr_pre:
                    try:
                        subprocess.run(_hdr_pre, shell=True, timeout=15, check=True)
                    except subprocess.CalledProcessError as exc:
                        warn(f"HDR enable exited with code {exc.returncode}")
                    except subprocess.TimeoutExpired:
                        warn("HDR enable timed out (15s)")
                    except OSError as exc:
                        warn(f"HDR enable failed ({type(exc).__name__})")
                    finally:
                        # The display state just changed; nothing cached
                        # from before the switch may be reused.
                        invalidate_display_probe()

            # Pre-launch hook — failures logged and surfaced, never block.
            display_done = time.monotonic()
            if pre_cmd and not self.isInterruptionRequested():
                try:
                    _run_hook(pre_cmd, timeout=30)
                except subprocess.CalledProcessError as exc:
                    warn(f"Pre-launch command exited with code {exc.returncode}")
                except subprocess.TimeoutExpired:
                    warn("Pre-launch command timed out (30s)")
                except OSError as exc:
                    warn(f"Pre-launch command failed ({type(exc).__name__})")

            # comet — here, not in phase 2: spawn_comet refreshes a stale GOG
            # token over the network (up to 15s), which froze the whole UI
            # when it ran on the main thread. Phase 2 registers the process,
            # or stops it if the game never starts.
            hook_done = time.monotonic()
            if comet and not self.isInterruptionRequested():
                prep["comet_ran"] = True
                try:
                    if login_future is not None:
                        # Wait for any refresh, but let spawn_comet re-read
                        # the credentials in case the user signed out.
                        login_future.result()
                    if not self.isInterruptionRequested():
                        prep["comet_proc"], prep["comet_warn"] = spawn_comet(self._config)
                except Exception as e:
                    prep["comet_warn"] = f"comet skipped — {e}"
            prep["timings"] = {
                "probes": probes_done - start,
                "HDR": display_done - probes_done,
                "hook": hook_done - display_done,
                "comet wait": time.monotonic() - hook_done,
            }
        except Exception as e:
            # Fail-soft: launch proceeds with whatever prep got through —
            # including hdr_post_cmd if the enable already ran — rather than
            # dying in prep.
            prep["warnings"].append("Launch preparation incomplete. See Game Log.")
            _NAGOLog.launch(f"[warn] launch prep failed: {type(e).__name__}")
        finally:
            if pool is not None:
                pool.shutdown(wait=True)
        # Sample before Popen, off the GUI thread. Don't guess if a drive is
        # offline or the pin changes between preparation and launch.
        if game.get("game_type") in ("proton", "gog") and not self.isInterruptionRequested():
            try:
                from .lifecycle.windows import snapshot
                from .prefix import resolve_prefix
                started = time.monotonic()
                prep["wine_before"] = snapshot(resolve_prefix(game, persist=False))
                prep.setdefault("timings", {})["Wine snapshot"] = time.monotonic() - started
            except Exception as exc:
                _NAGOLog.session(f"[warn] cannot snapshot Wine processes: {exc}")
        self.ready.emit(prep)


class _UpscalerLaunchWorker(_NAGOThread):
    """
    Finds the game's window, then hands its exact title back on the main
    thread (signal), where the upscaler is spawned. All Qt-touching code
    (NAGOLog, _upscale_procs) stays on the main thread.

    Finding the window, in order:
      1. By process — the window whose _NET_WM_PID is one of the game's
         processes: descendants of the launched process, plus (Proton/GOG)
         the Windows processes running in the game's prefix, the game's own
         exe preferred. Confirmed on hardware: through umu the window's PID
         is Rance9.exe itself, WINEPREFIX = NAGO's prefix. Exact window, any
         title language, no confusion with Steam/Discord/browser windows.
         (WM_CLASS is useless here: umu gives every game steam_app_default.)
      2. By title — whole-word overlap with the NAGO name, only after 8 s
         without a process match, so a not-yet-mapped game window can't lose
         to a lookalike title.

    Polls every 0.5 s from 1 s after launch, for up to 90 s (first launches
    that build a prefix or shader cache can take that long), and stops as
    soon as the game is no longer running. Gives up with an empty title — no
    more exe-stem guess, which almost never matched a Wine window and only
    started an upscaler that exited with "no window found".

    Each window is asked for its PID once (cached by window id), so after the
    first poll a probe costs one xprop call plus one per new window.
    """
    ready = pyqtSignal(str, str, str, int, str)  # bin, title ('' = none), model, game_id, log_msg

    _TITLE_FALLBACK_AFTER = 8.0

    def __init__(self, upscale_bin: str, upscale_model: str, game: dict,
                 running: dict, prefix: str = "",
                 initial_delay: float = 1.0, interval: float = 0.5,
                 timeout: float = 90.0, parent=None):
        super().__init__(parent)
        self._bin      = upscale_bin
        self._model    = upscale_model
        self._game     = game
        self._running  = running   # LaunchController._running_games — read only
        self._prefix   = prefix
        self.session = None
        self._delay    = initial_delay
        self._interval = interval
        self._timeout  = timeout

    def _game_pids(self) -> tuple:
        """(all game pids, pids of the game's own exe)."""
        gid = self._game["id"]
        entry = self._running.get(gid)
        if self.session and not self.session.failed:
            active = self.session.alive()
            if active:
                return active, active
        pids: set = set()
        if entry:
            try:
                pids |= _proc_descendants(entry[0].pid)
            except Exception:
                pass
        exe_pids: set = set()
        if self.session:
            return pids - self.session.excluded, set()
        if self._prefix:
            exe_name = Path(self._game.get("exe_path", "")).name.lower()
            for procs in _wine_procs_by_prefix([self._prefix]).values():
                for pid, winpath in procs:
                    pids.add(pid)
                    if exe_name and winpath.endswith("\\" + exe_name):
                        exe_pids.add(pid)
        return pids, exe_pids

    def run(self):
        gid       = self._game["id"]
        game_name = self._game.get("name", "")
        xprop_bin = shutil.which("xprop")
        if not xprop_bin:
            self.ready.emit(self._bin, "", self._model, gid,
                            "  window         xprop not found — can't find the game "
                            "window (install xorg-x11-utils / x11-utils)")
            return
        info: dict = {}   # wid -> (pid, title)
        started = time.monotonic()
        time.sleep(self._delay)
        attempt = 0
        while not self.isInterruptionRequested():
            attempt += 1
            elapsed = time.monotonic() - started
            if gid not in self._running:
                self.ready.emit(self._bin, "", self._model, gid,
                                "  window         game exited before its window appeared "
                                "— upscaler not started")
                return
            wids = _x11_client_windows(xprop_bin)
            for wid in wids:
                # Re-ask windows that had no title yet; PIDs never change.
                if wid not in info or not info[wid][1]:
                    info[wid] = _x11_window_info(xprop_bin, wid)
            pids, exe_pids = self._game_pids()
            # Newest-mapped first: a game's main window maps after any
            # splash it shows, and _NET_CLIENT_LIST is oldest-first.
            for want, how in ((exe_pids, "game exe"), (pids, "game process")):
                for wid in reversed(wids):
                    pid, title = info.get(wid, (None, ""))
                    if pid in want and title:
                        # Fresh title — it may have changed since cached.
                        title = _x11_window_info(xprop_bin, wid)[1] or title
                        self.ready.emit(
                            self._bin, title, self._model, gid,
                            f"  window         {title!r} — matched by {how} "
                            f"(pid {pid}, {elapsed:.1f}s, probe {attempt})")
                        return
            if elapsed >= self._TITLE_FALLBACK_AFTER:
                title = _match_window_title(
                    game_name, [info.get(w, (None, ""))[1] for w in wids
                                if not self.session or info.get(w, (None, ""))[0] not in self.session.excluded])
                if title:
                    self.ready.emit(
                        self._bin, title, self._model, gid,
                        f"  window         {title!r} — matched by title words, no "
                        f"process match ({elapsed:.1f}s, probe {attempt})")
                    return
            if elapsed >= self._timeout:
                self.ready.emit(self._bin, "", self._model, gid,
                                f"  window         none found after {self._timeout:.0f}s "
                                f"— upscaler not started (is the game on Wayland?)")
                return
            time.sleep(self._interval)


class PrefixStats(QObject):
    """Keep directory discovery and disk usage off the GUI thread.

    Only the Qt thread changes the snapshot. Coalesce list changes during a
    scan, and keep late exits queued even if du is already walking that path.
    """
    updated = pyqtSignal()
    _listed = pyqtSignal(object, object)
    _measured = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._aliases = {}
        self._dirs = set()
        self._sizes = {}
        self._pending = set()
        self._active = set()
        self._scanning = False
        self._rescan = False
        self._measure_enabled = False
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._folder_changed)
        self._watched = {}
        self._dirty = set()
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(750)
        self._debounce.timeout.connect(self.refresh_list)
        self._listed.connect(self._on_listed)
        self._measured.connect(self._on_measured)

    @staticmethod
    def _collect_dirs():
        root = get_prefixes_root()
        real_root = Path(os.path.realpath(root))
        with closing(db_con()) as con:
            pins = {row[0] for row in con.execute(
                "SELECT prefix_path FROM games WHERE prefix_path != '' "
                "UNION ALL SELECT prefix_path FROM history WHERE prefix_path != ''")}
        paths = {}
        try:
            # A custom root can contain unrelated installs. Only walk tracked
            # folders, pending installers, or recognizable Wine prefixes.
            for folder in prefix_directories(root):
                spelling = str(folder)
                real = str(real_root / folder.relative_to(root))
                if (spelling in pins or real in pins or folder.parent == root / PENDING
                        or has_wine_layout(folder)):
                    paths[spelling] = real
        except FileNotFoundError:
            pass  # The root can be absent until the first game is launched.
        known = set(paths.values())
        for pin in pins - paths.keys() - known:
            real = os.path.realpath(os.path.expanduser(pin))
            if real in ("/", str(real_root), str(real_root / PENDING), str(Path.home())):
                continue
            if real in known or os.path.isdir(real):
                paths[pin] = real
                known.add(real)
        # Proton's real pfx child is already measured by du on its parent.
        aliases = {}
        for spelling, real in paths.items():
            parent, name = os.path.split(real)
            canonical = parent if name == "pfx" and parent in known else real
            aliases[spelling] = aliases[real] = canonical
        return aliases

    def refresh_list(self, measure=True):
        self._measure_enabled |= measure
        if self._scanning:
            self._rescan = True
            return
        self._scanning = True
        threading.Thread(target=self._discover, name="nago-prefix-list", daemon=True).start()

    def _folder_changed(self, path):
        # A burst of Wine writes or a move through staging needs one refresh.
        owner = self._watched.get(path)
        if owner:
            self._dirty.add(owner)
        self._debounce.start()

    def _discover(self):
        watches = {}
        try:
            aliases = self._collect_dirs()
            root = get_prefixes_root()
            for folder in (root, root / PENDING):
                if folder.is_dir():
                    watches[str(folder)] = None
            # Shallow watches only. Never subscribe recursively to game trees.
            for path in set(aliases.values()):
                watches[path] = path
                for child in ("drive_c", "pfx/drive_c"):
                    drive = Path(path) / child
                    if drive.is_dir() and not drive.is_symlink():
                        watches[str(drive)] = path
        except Exception as exc:
            # Any error at all: without the signal below, _scanning would stay
            # on and no prefix size would update until a restart.
            _NAGOLog.session(f"[prefix-stats] discovery failed: {type(exc).__name__}: {exc}")
            aliases = None
        try:
            self._listed.emit(aliases, watches)
        except RuntimeError:
            return  # Window closed while the filesystem was busy.

    def _on_listed(self, aliases, watches=None):
        self._scanning = False
        if self._rescan:
            self._rescan = False
            self.refresh_list(self._measure_enabled)
            return
        if aliases is None:
            return  # Keep the last complete snapshot on transient errors.
        if watches is not None:
            current = set(self._watcher.directories())
            if removed := current - watches.keys():
                self._watcher.removePaths(list(removed))
            if added := watches.keys() - current:
                self._watcher.addPaths(list(added))
            self._watched = watches
        self._aliases = aliases
        previous = self._dirs
        self._dirs = set(aliases.values())
        # A deleted folder can be recreated at the same path while du is
        # walking the old one. Queue a fresh pass even if it is still active.
        changed = (self._dirty | (self._dirs - previous)) & self._dirs
        self._dirty.clear()
        for path in changed:
            self._sizes.pop(path, None)
        self._pending.update(changed & self._active)
        self._pending.intersection_update(self._dirs)
        for path in self._sizes.keys() - self._dirs:
            del self._sizes[path]
        if self._measure_enabled:
            self.start_measuring()
        self.updated.emit()

    def start_measuring(self):
        """Startup's delayed size pass reuses the initial directory snapshot."""
        self._measure_enabled = True
        self._pending.update(path for path in self._dirs - self._active
                             if self._sizes.get(path) is None)
        self._pump()

    def size_of(self, path: str):
        return self._sizes.get(self._aliases.get(str(path)))

    def remeasure(self, path: str):
        if not path:
            return
        known = self._aliases.get(str(path))
        if known is None:
            self.refresh_list()  # First launch may have created the prefix.
            return
        self._pending.add(known)
        self._pump()
        self.updated.emit()

    def summary(self) -> str:
        n = len(self._dirs)
        if not n:
            return "no prefixes"
        noun = "prefix" if n == 1 else "prefixes"
        if self._pending or self._active or len(self._sizes) < n:
            detail = "calculating…"
        elif None in self._sizes.values():
            detail = "size unavailable"
        else:
            detail = _human_size(sum(self._sizes.values()))
        return f"{n} {noun} · {detail}"

    def _pump(self):
        if self._active or not self._pending:
            return
        self._active, self._pending = self._pending, set()
        threading.Thread(target=self._run_du, args=(sorted(self._active),),
                         name="nago-prefix-size", daemon=True).start()

    def _run_du(self, batch):
        cmd = ["du", "-s", "-B1", "-x", "-0", "--", *batch]
        if shutil.which("ionice"):
            cmd = ["ionice", "-c", "3", *cmd]
        if shutil.which("nice"):
            cmd = ["nice", "-n", "19", *cmd]
        sizes = dict.fromkeys(batch)
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=600)
            # du still prints partial totals on errors, without identifying
            # which totals are complete. Leave this batch available for retry.
            result.check_returncode()
            for record in result.stdout.split(b"\0"):
                count, _, raw = record.partition(b"\t")
                path = os.fsdecode(raw)
                if count.isdigit() and path in sizes:
                    sizes[path] = int(count)
        except subprocess.CalledProcessError as exc:
            _NAGOLog.session(f"[prefix-stats] du: {os.fsdecode(exc.stderr or b'')[:300]}")
        except (OSError, subprocess.SubprocessError) as exc:
            _NAGOLog.session(f"[prefix-stats] du failed: {exc}")
        try:
            self._measured.emit(sizes)
        except RuntimeError:
            return  # Window closed during the walk.

    def _on_measured(self, sizes):
        # Removing a prefix during du can invalidate the entire batch.
        if self._active - self._dirs:
            self._pending.update(p for p, size in sizes.items()
                                 if size is None and p in self._dirs)
        for path, size in sizes.items():
            if path in self._dirs and path not in self._pending:
                self._sizes[path] = size
        self._active.clear()
        self._pump()
        self.updated.emit()
