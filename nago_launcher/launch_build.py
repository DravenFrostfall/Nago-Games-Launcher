"""Builds the command, environment and working folder for a game launch.

new_plan() + fill_plan() run on the main thread from LibraryPage._launch_game_phase2,
after the prep worker. They build a LaunchPlan; fill_plan raises LaunchAbort with the
message to show. The steps run in a fixed order, because each one layers onto
what the previous ones left in the env:

  1. switch_env       what the entry's switches ask for (NAGO's layer)
  2. build_command    runner: Steam / NW.js / native / Proton or System Wine
  3. resolve_cwd      the game's own folder
  4. apply_env_layers NAGO's switches, then global env, then the entry's own
                      env (Rule 12: what you type always wins)
  5. apply_optiscaler after your env, so your WINEDLLOVERRIDES keeps its entries
  6. apply_overlays   MangoHud, upscaler XWayland, then the MangoHud and
                      gamescope command wrappers (gamescope outermost)

Side effects that belong to a launch (prefix pinned, chmod +x, OptiScaler
linked, tool DPI written) happen here too; anything that has to be undone is
recorded on the plan so the caller can undo it if the launch never starts.
"""

import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .db import load_config
from .gog import SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL
from .icons import WINDOWS_EXE_EXTS
from .install_detect import _win_path_for_wine
from .logs import _NAGOLog
from .optiscaler import (
    optiscaler_cleanup_when_idle, optiscaler_deploy, optiscaler_route,
    parse_opti_setting, PROTON_OPTISCALER_NAMES,
)
from .common import OPTISCALER_HOME
from .prefix import (
    apply_user_env, find_umu_run, host_locale_available,
    mangohud_add_launcher_blacklist, mangohud_add_no_display, mangohud_fps_cycle,
    MANGOHUD_FPS_CYCLE_EXTRA, mangohud_uncapped_config, merge_mangohud_fps_limit,
    nago_fps_cycle, NAGO_MANAGED_ENV, no_wine_menu_entries, parse_dll_overrides, parse_env_lines,
    prefix_location_error, resolve_prefix,
)
from .proton import resolve_proton_value
from .removal import _LEGACY_DX_ENV
from .stores import nwjs_launch_cmd, nwjs_pin_session_auth, nwjs_runtime_ok
from .tools import (
    _ago, _filesystem_share_root, _game_shader_cache_dir, _newest_local_auto_proton,
    _per_game_shader_cache_on, _UMU_CHECK_EVERY_S, _umu_since,
    build_umu_env,
)
from .wine_reg import (
    _apply_tool_dpi_direct, _dpi_claim, _prefix_busy, _scale_dpi, _scale_skip_reason,
    _standin_font, _user_reg_path, _wine_path, _write_dpi_reg_file, _FONT_FILES,
)
from .assets import _nago_asset


class LaunchAbort(Exception):
    """A launch that can't go ahead. title/text are shown to the user."""
    def __init__(self, title: str, text: str):
        super().__init__(text)
        self.title, self.text = title, text


def runner_flags(game: dict) -> "tuple[bool, bool]":
    """(nwjs_active, nwjs_fallback) for an entry.

    nwjs_active: flagged for NW.js AND the configured runtime is usable now.
    nwjs_fallback: a Windows exe that isn't going through NW.js. A Windows
    exe can't run as a Linux process, so it goes to Proton whatever the
    runner says (an unticked NW.js box, a runner switched to Native by hand,
    or a row saved by an old build all land a .exe on a native entry)."""
    active = bool(game.get("use_nwjs")) and nwjs_runtime_ok(
        (load_config().get("nwjs_path", "") or "").strip())
    fallback = (not active
                and Path(game.get("exe_path") or "").suffix.lower() in WINDOWS_EXE_EXTS)
    return active, fallback


def _share_path(env: dict, path: str) -> None:
    """Let umu's container see a folder outside the already-shared ones."""
    root = _filesystem_share_root(path)
    if root and env.get("STEAM_COMPAT_LIBRARY_PATHS") is not None:
        have = env["STEAM_COMPAT_LIBRARY_PATHS"].split(":")
        if root not in have:
            env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(sorted(set(have + [root])))


@dataclass
class LaunchPlan:
    game: dict
    prep: dict
    config: dict
    launch_args: list
    typed_env: dict             # what the user typed for this entry
    global_env: dict
    nwjs_active: bool
    nwjs_fallback: bool
    is_proton_runtime: bool     # Proton/umu actually runs it (not Wine, not NW.js)
    gamescope_active: bool
    auto_env: dict = field(default_factory=dict)   # what NAGO's switches add
    cmd: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    cwd: "str | None" = None
    pfx: str = ""
    proton: str = ""            # resolved Proton choice (after fallback)
    umu_bin: str = ""
    umu_checks: list[str] = field(default_factory=list)
    reg_bin: str = ""           # binary that runs `reg add` for tool DPI
    wine_native: bool = False   # System Wine, not umu
    tool_dpi_wrapped: bool = False
    dpi_gen: object = None
    win_exe_path: str = ""
    blocked: list = field(default_factory=list)
    status: list = field(default_factory=list)     # status-bar lines, in order
    mh_on: bool = False
    upscale_bin: str = ""
    native_x11_note: str = ""
    gs_res: "tuple | None" = None

    @property
    def gtype(self) -> str:
        return self.game["game_type"]

    @property
    def launch_proton(self) -> str:
        return (self.proton or self.game.get("proton_path")
                or self.config.get("default_proton", ""))


def new_plan(host, game: dict, prep: dict) -> LaunchPlan:
    """An empty plan for this launch. host: the LibraryPage (config, env and
    argument parsing, prefix peer checks). Kept apart from fill_plan so the
    caller holds the plan even if a step fails halfway, and can undo what
    was already done."""
    nwjs_active, nwjs_fallback = runner_flags(game)
    return LaunchPlan(
        game=game, prep=prep, config=host.config,
        launch_args=host._parse_launch_args(game.get("launch_args", "")),
        typed_env=host._parse_env_vars(game.get("env_vars", "")),
        global_env=parse_env_lines(host.config.get("global_env", "")),
        nwjs_active=nwjs_active, nwjs_fallback=nwjs_fallback,
        is_proton_runtime=((game["game_type"] in ("proton", "gog") or nwjs_fallback)
                           and game.get("proton_path") != SYSTEM_WINE_SENTINEL
                           and not nwjs_active),
        gamescope_active=bool(prep["gamescope_active"]),
    )


def fill_plan(host, plan: LaunchPlan) -> None:
    """Run the steps in order (see the module docstring). Raises LaunchAbort."""
    switch_env(plan)
    build_command(host, plan)
    resolve_cwd(plan)
    apply_env_layers(plan)
    apply_optiscaler(plan)
    apply_overlays(plan)


# ── 1. NAGO's switches ─────────────────────────────────────────────────────────
def switch_env(plan: LaunchPlan) -> None:
    """Fill plan.auto_env from the entry's switches. Proton-only variables are
    only set when Proton actually runs the game, so the launch log never lists
    variables that can't apply."""
    game, prep, e = plan.game, plan.prep, {}
    proton = plan.is_proton_runtime

    # Japanese locale. Proton only honours HOST_LC_ALL for a host locale.
    if game.get("vn_jp_locale"):
        e.update({"LANG": "ja_JP.UTF-8", "HOST_LC_ALL": "ja_JP.UTF-8", "LANGUAGE": "ja_JP"})
        # System Wine has no Proton script to turn HOST_LC_ALL into LC_ALL and
        # uses the host's locales, so set LC_ALL and warn if it isn't installed.
        if game.get("proton_path") == SYSTEM_WINE_SENTINEL:
            e["LC_ALL"] = "ja_JP.UTF-8"
            if not host_locale_available("ja_JP.UTF-8"):
                _NAGOLog.launch("[warn] Japanese locale: ja_JP.UTF-8 isn't installed "
                                "on this system — System Wine will use your own "
                                "locale (Fedora: sudo dnf install glibc-langpack-ja)")
    if plan.nwjs_fallback and game["game_type"] == "native":
        _NAGOLog.launch("runner         native entry has a Windows executable "
                        "— launching through Proton")

    if game.get("use_wined3d") and proton:
        e["PROTON_USE_WINED3D"] = "1"
    if game.get("use_wow64") and proton:
        e["PROTON_USE_WOW64"] = "1"
    if game.get("legacy_dx") and proton:
        e.update(_LEGACY_DX_ENV)

    # Wayland. Under gamescope Wine's Wayland driver must be OFF (the game
    # draws into gamescope's XWayland); Proton Wineland turns it on by default
    # so it has to be said. Both spellings: builds read them in turn, the last
    # one wins. A Wayland value you typed (entry or global) wins and NAGO then
    # sets neither, or its other spelling would override yours.
    user_wl = {"PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND"} & (
        set(plan.typed_env) | set(plan.global_env))
    if plan.gamescope_active and proton and not user_wl:
        e["PROTON_ENABLE_WAYLAND"] = "0"
        e["PROTON_USE_WAYLAND"] = "0"
    if (game.get("use_wayland") and not game.get("upscale_enabled")
            and not plan.gamescope_active and proton):
        e["PROTON_ENABLE_WAYLAND"] = "1"
        e["PROTON_USE_WAYLAND"] = "1"

    # HDR. Under gamescope, gamescope owns HDR: DXVK_HDR only, and only when
    # it supports --hdr-enabled (otherwise HDR10 into an SDR surface looks
    # washed out). Direct: Proton's Wayland + HDR flags, both spellings.
    # Native games only need the display switch prep already did.
    if game.get("hdr_enabled") and not game.get("upscale_enabled"):
        if plan.gamescope_active:
            if proton and prep["gamescope_hdr_ok"]:
                e["DXVK_HDR"] = "1"
        elif proton:
            e["PROTON_ENABLE_WAYLAND"] = "1"
            e["PROTON_USE_WAYLAND"] = "1"
            e["PROTON_ENABLE_HDR"] = "1"
            e["PROTON_USE_HDR"] = "1"

    if proton:
        # FSR4 upgrade: always 1 (an old pinned version may be one Proton
        # refuses to fetch; a pin in the Env field still wins). Proton
        # Wineland's switch for the same thing is PROTON_UPSCALER_UPGRADE.
        if (game.get("fsr4_upgrade") or "").strip():
            e["PROTON_FSR4_UPGRADE"] = "1"
            e["PROTON_UPSCALER_UPGRADE"] = "1"
        # Sync: always explicit 1/0 so the launch log documents itself.
        # ntsync gets both conventions: PROTON_NO_NTSYNC (GE 10-10+, Proton 11)
        # and PROTON_USE_NTSYNC (GE 10-9). Each is inert where unread; don't
        # drop either based on a grep of current builds only.
        e["PROTON_NO_ESYNC"] = "1" if game.get("no_esync") else "0"
        e["PROTON_NO_FSYNC"] = "1" if game.get("no_fsync") else "0"
        no_nt = bool(game.get("no_ntsync"))
        e["PROTON_NO_NTSYNC"] = "1" if no_nt else "0"
        e["PROTON_USE_NTSYNC"] = "0" if no_nt else "1"
        # GStreamer video decode: FORCE_GST is the real name (Proton-CachyOS);
        # USE_GST kept as a harmless fallback spelling.
        if (game.get("video_decode_mode", "default") or "default") == "winegstreamer":
            e["PROTON_MEDIA_FORCE_GST"] = "1"
            e["PROTON_MEDIA_USE_GST"] = "1"

    # Only what differs from what you typed is NAGO's: a typed variable with
    # the same value stays yours.
    plan.auto_env = {k: v for k, v in e.items()
                     if k not in plan.typed_env or plan.typed_env[k] != v}


# ── 2. Runner and command ─────────────────────────────────────────────────────
def build_command(host, plan: LaunchPlan) -> None:
    game = plan.game
    if game["game_type"] == "steam":
        _steam_command(plan)
    elif plan.nwjs_active:
        _nwjs_command(plan)
    elif game["game_type"] == "native" and not plan.nwjs_fallback:
        _native_command(plan)
    else:
        _windows_command(host, plan)
        _tool_dpi(plan)


def _steam_command(plan: LaunchPlan) -> None:
    # steam:// URL: Steam handles Proton, runtime, cloud saves. Launch args
    # are Steam's business (its own launch options), so none are added.
    appid = (plan.game.get("exe_path") or "").strip()
    if not appid:
        raise LaunchAbort("No Steam Game",
                          "This entry has no Steam appid stored. Edit the game and pick one.")
    url = f"steam://rungameid/{appid}"
    steam_bin = shutil.which("steam") or shutil.which("steam-runtime")
    if steam_bin:
        plan.cmd = [steam_bin, url]
    elif shutil.which("xdg-open"):
        plan.cmd = ["xdg-open", url]
    else:
        raise LaunchAbort("Steam Not Found",
                          "Couldn't find the steam command on your PATH. "
                          "Make sure Steam is installed and accessible.")
    plan.env = os.environ.copy()


def _nwjs_command(plan: LaunchPlan) -> None:
    game = plan.game
    nw_bin = (load_config().get("nwjs_path", "") or "").strip()
    plan.env = os.environ.copy()
    plan.cmd = nwjs_launch_cmd(game["exe_path"], nw_bin, plan.launch_args)
    _NAGOLog.launch(f"NW.js          {nw_bin}")
    _NAGOLog.launch(f"NW.js game dir {Path(game['exe_path']).parent}")
    # A HOME you set redirects a home-seeking save plugin. Keep X11/audio
    # auth pointed at the real home so the window and sound still work.
    nw_home = (plan.typed_env.get("HOME") or plan.global_env.get("HOME") or "").strip()
    if nw_home:
        nwjs_pin_session_auth(plan.env)
        _NAGOLog.launch(f"NW.js home     {nw_home}  (from env vars)")


def _chmod_x(path: Path, what: str = "") -> None:
    if path.exists() and not os.access(str(path), os.X_OK):
        try:
            path.chmod(path.stat().st_mode | 0o111)
            _NAGOLog.launch(f"auto-chmod +x  {path}")
        except Exception as e:
            _NAGOLog.launch(f"[warn] chmod +x{what} failed: {e}")


def _native_command(plan: LaunchPlan) -> None:
    # You picked this file as the game, so a lost execute bit (common after
    # extracting an archive) is fixed. RenPy ships a matching binary under
    # lib/ that needs it too.
    exe = Path(plan.game["exe_path"])
    _chmod_x(exe)
    for lib in ("lib/py3-linux-x86_64", "lib/linux-x86_64"):
        _chmod_x(exe.parent / lib / exe.stem, " renpy bin")
    plan.cmd = [plan.game["exe_path"], *plan.launch_args]
    plan.env = os.environ.copy()


def _windows_command(host, plan: LaunchPlan) -> None:
    """Proton through umu, or System Wine (Tools only)."""
    game, gid = plan.game, plan.game.get("id")
    # Id-anchored and pinned (see resolve_prefix); never start into a prefix
    # whose drive isn't there.
    pfx = plan.pfx = str(resolve_prefix(game, persist=True))
    loc_err = prefix_location_error(pfx)
    if loc_err:
        _NAGOLog.launch(f"[abort] prefix location missing: {pfx}")
        raise LaunchAbort("Prefix Not Available", loc_err)

    proton = game.get("proton_path") or plan.config.get("default_proton", "")
    proton, note = resolve_proton_value(proton, plan.config)
    if note:
        _NAGOLog.launch(f"Proton fallback {note}")
    plan.proton = proton

    if proton == SYSTEM_WINE_SENTINEL:
        # Tools only (the dialog offers it only for tools). No umu, no Proton.
        wine = shutil.which("wine")
        if not wine:
            from .common import _util
            raise LaunchAbort(
                "System Wine Not Found",
                f"This {_util} is set to launch with System Wine, but no "
                "'wine' binary was found on PATH.\n\n"
                "Install Wine via your package manager, or edit this "
                f"{_util} and pick a Proton build instead.")
        plan.cmd = [wine, game["exe_path"], *plan.launch_args]
        plan.env = os.environ.copy()
        plan.env["WINEPREFIX"] = pfx
        plan.reg_bin, plan.wine_native = wine, True
        _NAGOLog.launch(f"runner         system wine ({wine})")
        return

    umu_bin = find_umu_run()
    if not umu_bin:
        raise LaunchAbort(
            "umu-launcher Not Found",
            "umu-launcher is required to launch Proton games but 'umu-run' isn't installed.\n\n"
            "Install it from Settings → umu-launcher.")

    # umu's PROTONPATH wants the Proton folder, not the proton script.
    # The two auto choices pass through as codenames.
    if proton in (UMU_DEFAULT_SENTINEL, "GE-Proton"):
        proton_arg = proton
    elif proton:
        p = Path(proton).resolve()
        if p.is_file() and p.name == "proton":
            proton_arg = str(p.parent)
        elif p.is_dir():
            proton_arg = str(p)
        else:
            proton_arg = proton
    else:
        proton_arg = ""
    proton_arg = proton_arg or "GE-Proton"

    # Protonfixes off: its loose matcher applied other games' fixes. No GAMEID
    # or STORE is passed, so umu applies none.
    env = plan.env = build_umu_env(os.environ.copy(), wineprefix=pfx, proton_path=proton_arg,
                                   game_id="", store="",
                                   extra_share_paths=[game.get("exe_path", "")],
                                   disable_protonfixes=True)

    # Shared prefix: umu's default verb waits for the prefix's wineserver to
    # exit, so a second launch into a busy prefix just hangs. umu's FAQ says
    # runinprefix for the second and later launches. (Not used for
    # winetricks/winecfg: protonfixes, which runs those, needs the default.)
    try:
        peers = host._prefix_peers_running(pfx, gid)
    except Exception:
        peers = []
    if peers:
        env["PROTON_VERB"] = "runinprefix"
        _NAGOLog.launch(
            f"shared prefix    {len(peers)} peer(s) already running in this "
            f"prefix ({', '.join(peers)}) — PROTON_VERB=runinprefix")
        # Concurrent launches must use the same Proton, or the prefix can be
        # corrupted. The peer is already live, so warn rather than block.
        try:
            mismatch = host._prefix_peer_runner_mismatch(pfx, gid, proton_arg)
        except Exception:
            mismatch = []
        if mismatch:
            plan.status.append(
                f"Warning: running in a prefix already in use by "
                f"{', '.join(mismatch)} under a different Proton build — "
                f"this can corrupt the prefix.")
            _NAGOLog.launch(
                f"shared prefix    RUNNER MISMATCH vs {', '.join(mismatch)} "
                f"(this launch: {proton_arg})")

    # Launch speed: umu's runtime update check and the auto runners' GitHub
    # check run at most once a day (_UMU_CHECK_EVERY_S). Through auto_env, so
    # a UMU_RUNTIME_UPDATE you set wins.
    rt_ago = _umu_since("runtime")
    if rt_ago is not None and rt_ago < _UMU_CHECK_EVERY_S:
        plan.auto_env["UMU_RUNTIME_UPDATE"] = "0"
        _NAGOLog.launch(f"umu runtime      update check skipped (checked {_ago(rt_ago)})")
    else:
        plan.umu_checks.append("runtime")
        _NAGOLog.launch("umu runtime      update check (daily)")
    auto_kind = ("UMU-Proton" if proton_arg in (UMU_DEFAULT_SENTINEL, "umu", "UMU-Proton")
                 else "GE-Proton" if proton_arg == "GE-Proton" else "")
    if auto_kind:
        p_ago = _umu_since(auto_kind)
        # When due, umu resolves the channel itself. Don't enumerate builds
        # on disk unless we can actually use a local one.
        local = (_newest_local_auto_proton(auto_kind)
                 if p_ago is not None and p_ago < _UMU_CHECK_EVERY_S else "")
        if local:
            env["PROTONPATH"] = local
            _NAGOLog.launch(f"auto proton      {auto_kind} → {Path(local).name} "
                            f"(local; check attempted {_ago(p_ago)})")
        else:
            plan.umu_checks.append(auto_kind)
            _NAGOLog.launch(f"auto proton      {auto_kind}: umu checks GitHub for the latest (daily)")
    plan.cmd = [umu_bin, game["exe_path"], *plan.launch_args]
    plan.umu_bin, plan.reg_bin, plan.wine_native = umu_bin, umu_bin, False


def _tool_dpi(plan: LaunchPlan) -> None:
    """Utility scaling: the global rule (Settings › Wine & Proton) — LogPixels
    (both keys) for the run, put back on exit. Utilities only: games never
    reach the write below. Skipped for Off/100%, winecfg, and a prefix with
    its own DPI set in winecfg.

    Idle prefix with a user.reg: written straight into the file. A busy one
    is skipped — waiting for it here would freeze the UI, and changing it
    under whatever runs there is what the rule avoids. Brand-new (or a
    Steam/Heroic prefix with two registries): one `reg import` runs inside
    the child command, before the tool. System Wine also needs the
    AppCompatFlags HIGHDPIAWARE flag (in the same .reg file) to stretch a
    DPI-unaware app, and a fresh wineserver (`wineserver -k`) so the tool
    doesn't join the warm session from the import and miss the new DPI.
    Proton's Wine does both by itself."""
    game = plan.game
    if not game.get("is_tool"):
        return
    pfx = plan.pfx
    dpi = _scale_dpi()
    _why = _scale_skip_reason(pfx, dpi, game.get("exe_path", ""))
    _reg_file = _user_reg_path(pfx) if pfx else None
    _has_reg = _reg_file is not None and _reg_file.is_file()
    if not _why and _has_reg and _prefix_busy(pfx):
        _why = "prefix in use — runs at its current size"
    if _why:
        _NAGOLog.launch(f"tool DPI       skipped — {_why}")
        return
    plan.tool_dpi_wrapped = True
    plan.win_exe_path = (_win_path_for_wine(game.get("exe_path", ""))
                         if plan.wine_native else "")
    # Claim first: it records the values in place, which the exit restore
    # (or an aborted launch) puts back.
    font = _standin_font(pfx, plan.wine_native)
    plan.dpi_gen = _dpi_claim(pfx, plan.win_exe_path, dpi=dpi, font=font)
    direct = _apply_tool_dpi_direct(pfx, dpi, plan.win_exe_path, font=font)
    how = {"written": "written to user.reg",
           "unchanged": "already set in user.reg"}.get(
        direct, "via one reg import before the tool (new prefix)")
    if not direct:
        _rf = _write_dpi_reg_file(dpi, plan.win_exe_path, font)
        if _rf is None:
            _NAGOLog.launch("tool DPI       skipped — couldn't write the .reg file")
            return
        cmds = [shlex.join([plan.reg_bin, "reg", "import", _wine_path(_rf)]) + " >/dev/null 2>&1",
                shlex.join(["rm", "-f", str(_rf)])]
        # Inter backup for the stand-ins (no Arial expected), once the
        # import has built the prefix.
        if font == "Inter":
            _fd = Path(pfx) / "drive_c" / "windows" / "Fonts"
            for _src, _dst in _FONT_FILES:
                cmds.append(shlex.join(["cp", "-n", str(_nago_asset("assets", _src)),
                                        str(_fd / _dst)]) + " 2>/dev/null")
        if plan.wine_native:
            wsrv = shutil.which("wineserver")
            if wsrv:
                cmds.append(shlex.join([wsrv, "-k"]) + " >/dev/null 2>&1")
        plan.cmd = ["/bin/sh", "-c", "; ".join(cmds) + '; exec "$@"', "sh", *plan.cmd]
    # All three outcomes logged, so "scale not working" can be diagnosed.
    if plan.win_exe_path:
        flag = f"HIGHDPIAWARE=applied ({plan.win_exe_path})"
    elif plan.wine_native:
        flag = (f"HIGHDPIAWARE=SKIPPED (no drive_c mapping resolved for "
                f"{game.get('exe_path', '?')!r})")
    else:
        flag = "HIGHDPIAWARE=n/a (Proton runtime)"
    _NAGOLog.launch(f"tool DPI       LogPixels={dpi}  text: {font}  {flag}  {how}  (restored on exit)")


# ── 3. Working folder ─────────────────────────────────────────────────────────
def resolve_cwd(plan: LaunchPlan) -> None:
    """The exe's folder, so the game finds its data files. Never NAGO's own
    folder for a Windows game: the exe's folder if it exists even when the
    exe check is flaky, else the prefix. Steam keeps None."""
    if plan.gtype == "steam":
        return
    exe = Path(plan.game.get("exe_path") or "")
    parent = exe.parent
    if exe.exists() and exe.is_file():
        plan.cwd = str(parent)
    elif str(parent) not in ("", ".") and parent.is_dir():
        plan.cwd = str(parent)
        _NAGOLog.launch(f"cwd fallback     exe not resolved as file; using parent dir: {plan.cwd}")
    elif plan.pfx and Path(plan.pfx).is_dir():
        plan.cwd = plan.pfx
        _NAGOLog.launch(f"cwd fallback     exe dir unavailable; using prefix dir: {plan.cwd}")
    else:
        _NAGOLog.launch("cwd fallback     no valid dir found; launching with NAGO's cwd")


# ── 4. Env layers ─────────────────────────────────────────────────────────────
def apply_env_layers(plan: LaunchPlan) -> None:
    """NAGO's switches, then global env, then the entry's own (Rule 12).
    NAGO_MANAGED_ENV keys can't be set from either user layer; they're
    reported instead of dropped silently. HOME only reaches NW.js and
    native launches (under Proton umu would fill it with a second copy of
    its runtimes)."""
    game, env, auto = plan.game, plan.env, plan.auto_env
    home_ok = plan.nwjs_active or (plan.gtype == "native" and not plan.nwjs_fallback)

    # Per-game shader cache (opt-in in Settings). NAGO's layer, so your own
    # MESA_SHADER_CACHE_DIR still wins.
    if not game.get("is_tool") and _per_game_shader_cache_on():
        try:
            sc = _game_shader_cache_dir(game["id"])
            sc.mkdir(parents=True, exist_ok=True)
            auto.setdefault("MESA_SHADER_CACHE_DIR", str(sc))
            auto.setdefault("__GL_SHADER_DISK_CACHE_PATH", str(sc))
            _share_path(env, str(sc))
            _NAGOLog.launch(f"shader cache     per game: {sc}")
        except Exception as e:
            _NAGOLog.launch(f"shader cache     shared (couldn't make the per-game one: {e})")

    apply_user_env(env, auto, allow_home=home_ok)
    typed, glob = plan.typed_env, plan.global_env
    for k in sorted(set(glob) | set(typed)):
        yours = typed.get(k, glob.get(k))
        if k in auto and k not in NAGO_MANAGED_ENV and auto[k] != yours:
            _NAGOLog.launch(f"env            your {k}={yours} overrides NAGO's {auto[k]}")
    blocked = apply_user_env(env, glob, allow_home=home_ok)
    if typed:
        blocked += [k for k in apply_user_env(env, typed, allow_home=home_ok)
                    if k not in blocked]
    plan.blocked = blocked

    # Respect the final env, including a user opting out on a due day.
    if "runtime" in plan.umu_checks and env.get("UMU_RUNTIME_UPDATE") == "0":
        plan.umu_checks.remove("runtime")
        _NAGOLog.launch("umu runtime      check disabled by environment")


# ── 5. OptiScaler ─────────────────────────────────────────────────────────────
def apply_optiscaler(plan: LaunchPlan) -> None:
    """Game-only OptiScaler: linked into the exe's folder for this run and
    taken out once the prefix is idle (optiscaler.py). Or Proton's own
    (prefix-wide) when that route is chosen."""
    game, env = plan.game, plan.env
    dll = (game.get("optiscaler_dll") or "").strip()
    windows = plan.gtype in ("proton", "gog") and not plan.nwjs_active
    if dll and windows:
        route, why = optiscaler_route()
        if route == "proton":
            _optiscaler_proton(plan, dll, why)
        elif env.get("WINEPREFIX"):
            _optiscaler_nago(plan, dll)
    if plan.pfx:            # Proton or System Wine ran it
        no_wine_menu_entries(env)
    _report_env(plan)


def _optiscaler_proton(plan: LaunchPlan, dll: str, why: str) -> None:
    env = plan.env
    po = parse_opti_setting(dll)
    name = (po["dll"] if po["method"] == "dll" and po["dll"] in PROTON_OPTISCALER_NAMES
            else "dxgi.dll")
    env.setdefault("PROTON_USE_OPTISCALER", "1")
    env.setdefault("PROTON_OPTISCALER_NAME", name)
    _NAGOLog.launch(
        ("[warn] optiscaler    " + why + " — using Proton's instead "
         "(Settings → Tools to install NAGO's). " if why else
         "optiscaler     managed by Proton. ")
        + f"PROTON_USE_OPTISCALER=1 as {env['PROTON_OPTISCALER_NAME']}; "
        "needs GE-Proton 11+ or Proton-CachyOS, and loads prefix-wide "
        "(launchers too).")
    skipped = [n for n, on in (
        ("loading through an ASI loader", po["method"] == "asi"),
        (f"{po['dll']} (not in Proton's package)",
         po["method"] == "dll" and po["dll"] not in PROTON_OPTISCALER_NAMES),
        ("OptiPatcher", po["patcher"])) if on]
    if skipped:
        _NAGOLog.launch("[warn] optiscaler    Proton's OptiScaler can't do: "
                        + ", ".join(skipped) + " — skipped.")


def _optiscaler_nago(plan: LaunchPlan, dll: str) -> None:
    env, game = plan.env, plan.game
    res = optiscaler_deploy(game, dll, env["WINEPREFIX"])
    if res is None:
        return
    # Its DLL name (or the ASI loader's) joins your first n,b group
    # ("dinput8=n,b" → "dinput8,winmm=n,b"), else a new group. Names your
    # own WINEDLLOVERRIDES already covers stay as you set them.
    wdo = env.get("WINEDLLOVERRIDES", "").strip()
    covered, _ = parse_dll_overrides(wdo)
    add = [n for n in res["overrides"] if n.lower() not in covered]
    if add:
        groups = [g.strip() for g in wdo.split(";") if g.strip()]
        for i, g in enumerate(groups):
            lhs, eq, mode = g.partition("=")
            if eq and mode.replace(" ", "").lower() == "n,b":
                groups[i] = f"{lhs.strip().rstrip(',')},{','.join(add)}=n,b"
                break
        else:
            groups.append(",".join(add) + "=n,b")
        env["WINEDLLOVERRIDES"] = ";".join(groups)
    _NAGOLog.launch(f"optiscaler     WINEDLLOVERRIDES={env['WINEDLLOVERRIDES']}")
    _share_path(env, str(OPTISCALER_HOME))
    # Waits for the prefix to go idle, so a failed start, a launcher
    # hand-off and a normal exit all end the same way.
    optiscaler_cleanup_when_idle(game["id"], env["WINEPREFIX"], res["gen"])


def _report_env(plan: LaunchPlan) -> None:
    """Reserved keys you set, and the LC_ALL fix-up for Proton."""
    env = plan.env
    if "HOME" in plan.blocked:
        _NAGOLog.launch("env            HOME= ignored — only NW.js and native "
                        "launches use it; under Proton umu would fill it with a "
                        "second copy of its runtimes")
    if plan.blocked:
        plan.status.append(
            f"Ignored {len(plan.blocked)} reserved env var(s): {', '.join(plan.blocked)}")
    # Proton drops LC_ALL unless HOST_LC_ALL is set, so mirror yours into it
    # (unless you set HOST_LC_ALL yourself).
    if plan.is_proton_runtime:
        lc = (plan.typed_env.get("LC_ALL") or plan.global_env.get("LC_ALL") or "").strip()
        host = (plan.typed_env.get("HOST_LC_ALL") or plan.global_env.get("HOST_LC_ALL") or "").strip()
        if lc and not host and env.get("LC_ALL"):
            env["HOST_LC_ALL"] = env["LC_ALL"]
            _NAGOLog.launch(f"locale         HOST_LC_ALL={env['LC_ALL']} "
                            f"(mirrored from your LC_ALL — Proton ignores LC_ALL alone)")


# ── 6. Overlays and wrappers ──────────────────────────────────────────────────
def apply_overlays(plan: LaunchPlan) -> None:
    _mangohud_env(plan)
    _upscaler_env(plan)
    _wrappers(plan)


def _mangohud_env(plan: LaunchPlan) -> None:
    """The MangoHud switch forces MANGOHUD=1. Off with an FPS cap: MangoHud
    runs hidden, just for the cap, unless you set MANGOHUD=0 yourself.
    Not through NW.js (the wrapper hangs nw). Steam entries never get it."""
    game, env = plan.game, plan.env
    fps = int(game.get("fps_limit", 0) or 0)
    mh_user = (plan.typed_env.get("MANGOHUD") or plan.global_env.get("MANGOHUD") or "").strip()
    switch_on = bool(game.get("mangohud_enabled", 0))
    hidden = plan.gtype != "steam" and not switch_on and fps > 0 and mh_user != "0"
    plan.mh_on = plan.gtype != "steam" and (switch_on or hidden)
    if plan.mh_on and plan.nwjs_active:
        _NAGOLog.launch("mangohud       skipped (not supported through NW.js)")
    if not plan.mh_on or plan.nwjs_active:
        return
    env["MANGOHUD"] = "1"
    cycle, src = mangohud_fps_cycle(game.get("exe_path", ""), plan.gtype,
                                    env.get("MANGOHUD_CONFIGFILE", ""))
    if fps:
        env["MANGOHUD_CONFIG"] = merge_mangohud_fps_limit(
            env.get("MANGOHUD_CONFIG", ""), fps, nago_fps_cycle(cycle))
        _NAGOLog.launch(
            f"mangohud fps   start {fps}, Shift+F1 cycle from "
            + (src if cycle else "(no fps_limit list found — unlimited)")
            + " + " + "+".join(str(v) for v in MANGOHUD_FPS_CYCLE_EXTRA))
    else:
        unc = mangohud_uncapped_config(env.get("MANGOHUD_CONFIG", ""), cycle)
        if unc != env.get("MANGOHUD_CONFIG", ""):
            env["MANGOHUD_CONFIG"] = unc
            _NAGOLog.launch(f"mangohud fps   start unlimited (your list in {src} "
                            f"starts at {cycle[0]}; Shift+F1 still cycles it)")
    if hidden:
        env["MANGOHUD_CONFIG"] = mangohud_add_no_display(env.get("MANGOHUD_CONFIG", ""))
        _NAGOLog.launch("mangohud       HUD hidden (FPS cap only — Right Shift+F12 shows it)")
    # Keep the HUD off store launchers that share the game's prefix.
    if plan.gtype in ("proton", "gog"):
        _cfg, _labels, _dropped = mangohud_add_launcher_blacklist(
            env.get("MANGOHUD_CONFIG", ""), game.get("exe_path", ""), plan.pfx)
        if _labels:
            env["MANGOHUD_CONFIG"] = _cfg
            _NAGOLog.launch("mangohud       hidden on store launchers in this prefix: "
                            + ", ".join(_labels))
        if _dropped:
            _NAGOLog.launch("mangohud       not hidden on (MangoHud's 255-character limit): "
                            + ", ".join(_dropped))


def _upscaler_env(plan: LaunchPlan) -> None:
    """The AI upscaler captures X11/XWayland windows only. Set before the
    launch log so the logged env is what the game gets."""
    game, env = plan.game, plan.env
    if game.get("upscale_enabled") and plan.gtype != "steam":
        plan.upscale_bin = shutil.which("upscale") or ""
    if not plan.upscale_bin:
        return
    if plan.gtype in ("proton", "gog"):
        # Both spellings forced to 0: neither is reserved, so a
        # PROTON_USE_WAYLAND=1 from your env could still be here, and the
        # build applies the last one present.
        env["PROTON_ENABLE_WAYLAND"] = "0"
        env["PROTON_USE_WAYLAND"] = "0"
    elif plan.gtype == "native":
        # SDL3 opens a Wayland window by default: ask for X11 under both SDL
        # names, unless your environment already sets one (that wins).
        sdl_user = env.get("SDL_VIDEODRIVER") or env.get("SDL_VIDEO_DRIVER")
        if sdl_user:
            plan.native_x11_note = (f"SDL_VIDEODRIVER={sdl_user} kept from your "
                                    f"environment (x11 needed for capture)")
        else:
            env["SDL_VIDEODRIVER"] = "x11"
            env["SDL_VIDEO_DRIVER"] = "x11"
            plan.native_x11_note = "SDL_VIDEODRIVER=x11 injected (SDL games use XWayland)"


def _wrappers(plan: LaunchPlan) -> None:
    """Final order: gamescope … -- mangohud <game>.

    MANGOHUD=1 only reaches Vulkan games (it enables the implicit layer);
    OpenGL needs the `mangohud` wrapper's LD_PRELOAD. Inside gamescope so the
    HUD draws on the game, not on gamescope's surface."""
    game = plan.game
    if plan.mh_on and not plan.nwjs_active:
        mh = shutil.which("mangohud")
        if mh:
            plan.cmd = [mh, *plan.cmd]
            _NAGOLog.launch(f"mangohud       wrapper ({mh})")
        else:
            _NAGOLog.launch("[warn] mangohud wrapper not on PATH — "
                            "Vulkan games still get the HUD via the implicit "
                            "layer, OpenGL games won't")
    if plan.gamescope_active:
        w, h, r = plan.gs_res = plan.prep["gamescope_res"] or (1920, 1080, 60)
        gs = [shutil.which("gamescope"), "-W", str(w), "-H", str(h), "-r", str(r), "-f"]
        if game.get("hdr_enabled") and not game.get("upscale_enabled"):
            if plan.prep["gamescope_hdr_ok"]:
                gs.append("--hdr-enabled")
            else:
                _NAGOLog.launch("[warn] installed gamescope doesn't support --hdr-enabled; "
                                "HDR signalling skipped (upgrade to v3.13+)")
        plan.cmd = gs + ["--"] + plan.cmd
