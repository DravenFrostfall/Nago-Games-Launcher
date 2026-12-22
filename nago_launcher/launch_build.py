"""Builds the command, environment and working folder for a game launch.

new_plan() + fill_plan() run on the main thread from LaunchController._launch_game_phase2,
after the prep worker. They build a LaunchPlan; fill_plan raises LaunchAbort with the
message to show. The steps run in a fixed order, because each one layers onto
what the previous ones left in the env:

  1. switch_env       what the entry's switches ask for (NAGO's layer)
  2. build_command    runner: Steam / NW.js / native / Proton or System Wine
  3. resolve_cwd      the game's own folder
  4. apply_env_layers NAGO's switches, then global env, then the entry's own
                      env, excluding managed keys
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

from .config import get_setting
from .gog import UMU_DEFAULT_SENTINEL
from .runners import LaunchAbort, Runner, game_runner, nwjs_path
from .launch_env import apply_env_layers, report_env, switch_env, windows_env
from .install_detect import _win_path_for_wine
from .logs import _NAGOLog
from .optiscaler import (
    optiscaler_cleanup_when_idle, optiscaler_deploy, optiscaler_route,
    proton_optiscaler_name, proton_optiscaler_pick,
    parse_opti_setting, PROTON_OPTISCALER_ENV, PROTON_OPTISCALER_NAMES,
    proton_supports_optiscaler,
)
from .common import OPTISCALER_HOME, RESHADE_HOME
from .reshade import reshade_deploy
from .prefix_paths import wine_data_root
from .prefix import (
    mangohud_add_launcher_blacklist, mangohud_fps_cycle,
    builtin_overrides, no_wine_menu_entries, parse_dll_overrides, parse_env_lines,
    PrefixLookupError, prefix_location_error, resolve_prefix, writecopy_stores,
)
from .game_settings import FpsLimiter, fps_choice
from .launch_options import (
    parse_env_vars, parse_launch_args,
    MANGOHUD_FPS_CYCLE_EXTRA, mangohud_add_no_display,
    mangohud_uncapped_config, merge_mangohud_fps_limit, nago_fps_cycle,
)
from .stores import nwjs_launch_cmd, nwjs_pin_session_auth
from .tools import (
    _ago, _filesystem_share_root, _game_shader_cache_dir, _newest_local_auto_proton,
    _per_game_shader_cache_on, _UMU_CHECK_EVERY_S, _umu_since,
)
from .wine_reg import (
    _apply_tool_dpi_direct, _dpi_claim, _prefix_busy, _scale_dpi, _scale_skip_reason,
    _standin_font, _user_reg_path, _wine_path, _write_dpi_reg_file, _FONT_FILES,
)
from .assets import _nago_asset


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
    runner: Runner
    launch_args: list
    typed_env: dict             # what the user typed for this entry
    global_env: dict
    gamescope_active: bool
    auto_env: dict = field(default_factory=dict)   # what NAGO's switches add
    cmd: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    cwd: "str | None" = None
    pfx: str = ""
    umu_checks: list[str] = field(default_factory=list)
    tool_dpi_wrapped: bool = False
    dpi_gen: object = None
    win_exe_path: str = ""
    blocked: list = field(default_factory=list)
    status: list = field(default_factory=list)     # status-bar lines, in order
    mh_on: bool = False
    upscale_bin: str = ""
    upscale_env: dict = field(default_factory=dict)
    native_x11_note: str = ""
    gs_res: "tuple | None" = None

    @property
    def gtype(self) -> str:
        return self.game["game_type"]

    @property
    def umu_bin(self) -> str:
        return self.runner.binary if self.runner.kind == "umu" else ""

    @property
    def wine_native(self) -> bool:
        return self.runner.kind == "wine"

    @property
    def reg_bin(self) -> str:
        return self.runner.binary


def new_plan(host, game: dict, prep: dict) -> LaunchPlan:
    """An empty plan for this launch. host: the LaunchController (config and
    prefix peer checks). Kept apart from fill_plan so the
    caller holds the plan even if a step fails halfway, and can undo what
    was already done."""
    config = dict(host.config)
    return LaunchPlan(
        game=game, prep=prep, runner=game_runner(game, config, nwjs_path(game, config)),
        launch_args=parse_launch_args(game.get("launch_args", "")),
        typed_env=parse_env_vars(game.get("env_vars", "")),
        global_env=parse_env_lines(get_setting("global_env", config)),
        gamescope_active=bool(prep["gamescope_active"]),
    )


def fill_plan(host, plan: LaunchPlan) -> None:
    """Run the steps in order (see the module docstring). Raises LaunchAbort."""
    switch_env(plan)
    build_command(host, plan)
    resolve_cwd(plan)
    _shader_cache(plan)
    apply_env_layers(plan)
    apply_optiscaler(plan)
    apply_overlays(plan)


# ── 2. Runner and command ─────────────────────────────────────────────────────
def build_command(host, plan: LaunchPlan) -> None:
    if plan.runner.kind == "steam":
        appid = plan.game["exe_path"].strip()
        plan.cmd = [plan.runner.binary, f"steam://rungameid/{appid}"]
        plan.env = os.environ.copy()
    elif plan.runner.kind == "nwjs":
        _nwjs_command(plan)
    elif plan.runner.kind == "native":
        _native_command(plan)
    else:
        _windows_command(host, plan)
        _tool_dpi(plan)


def _nwjs_command(plan: LaunchPlan) -> None:
    game = plan.game
    nw_bin = plan.runner.binary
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
    exe = Path(plan.runner.binary)
    _chmod_x(exe)
    for lib in ("lib/py3-linux-x86_64", "lib/linux-x86_64"):
        _chmod_x(exe.parent / lib / exe.stem, " renpy bin")
    plan.cmd = [plan.runner.binary, *plan.launch_args]
    plan.env = os.environ.copy()


def _windows_command(host, plan: LaunchPlan) -> None:
    """Proton through umu, or System Wine (Tools only)."""
    game, gid = plan.game, plan.game.get("id")
    # Id-anchored and pinned (see resolve_prefix); never start into a prefix
    # whose drive isn't there.
    try:
        pfx = plan.pfx = str(resolve_prefix(game, persist=True))
    except PrefixLookupError as exc:
        raise LaunchAbort("Prefix Not Available", str(exc)) from exc
    loc_err = prefix_location_error(pfx)
    if loc_err:
        _NAGOLog.launch(f"[abort] prefix location missing: {pfx}")
        raise LaunchAbort("Prefix Not Available", loc_err)

    runner = plan.runner
    if runner.fallback_note:
        _NAGOLog.launch(f"Proton fallback {runner.fallback_note}")
    plan.cmd = [runner.binary, game["exe_path"], *plan.launch_args]
    env = plan.env = windows_env(runner, pfx, [game["exe_path"]])
    if plan.wine_native:
        _NAGOLog.launch(f"runner         system wine ({runner.binary})")
        return
    proton_arg = runner.proton_arg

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

    # Store launchers' copy protection checks memory behaviour that GE-Proton
    # only matches with writecopy. Through auto_env, so your own value wins.
    stores = writecopy_stores(pfx, game.get("exe_path", ""))
    if stores:
        plan.auto_env["PROTON_USE_WRITECOPY"] = "1"
        _NAGOLog.launch(f"writecopy        on ({', '.join(stores)}) — PROTON_USE_WRITECOPY=1, "
                        "read by GE-Proton only")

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
                 # A peer already runs in this prefix: a build downloaded now
                 # would put two Proton versions in it at once.
                 if peers or (p_ago is not None and p_ago < _UMU_CHECK_EVERY_S) else "")
        if local:
            env["PROTONPATH"] = local
            why = "prefix in use" if peers else f"check attempted {_ago(p_ago)}"
            _NAGOLog.launch(f"auto proton      {auto_kind} → {Path(local).name} (local; {why})")
        else:
            plan.umu_checks.append(auto_kind)
            _NAGOLog.launch(f"auto proton      {auto_kind}: umu checks GitHub for the latest (daily)")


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
            _fd = wine_data_root(pfx) / "drive_c" / "windows" / "Fonts"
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
    if exe.is_file():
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
def _shader_cache(plan: LaunchPlan) -> None:
    game, env, auto = plan.game, plan.env, plan.auto_env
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


# ── 5. OptiScaler ─────────────────────────────────────────────────────────────
def apply_optiscaler(plan: LaunchPlan) -> None:
    """Game-only OptiScaler: linked into the exe's folder for this run and
    taken out once the prefix is idle (optiscaler.py). Or Proton's own
    (prefix-wide) when that route is chosen."""
    game, env = plan.game, plan.env
    dll = (game.get("optiscaler_dll") or "").strip()
    gen = None
    windows = plan.gtype in ("proton", "gog") and plan.runner.kind != "nwjs"
    if dll and windows:
        route, why = optiscaler_route(dll, system_wine=plan.runner.kind == "wine")
        if route == "off":
            _NAGOLog.launch(f"[warn] optiscaler    skipped. {why}")
        elif route == "proton":
            _optiscaler_proton(plan, dll, why)
        elif env.get("WINEPREFIX"):
            gen = _optiscaler_nago(plan, dll)
    if windows and not game.get("is_tool") and env.get("WINEPREFIX"):
        _reshade(plan, gen)
    if plan.pfx:            # Proton or System Wine ran it
        no_wine_menu_entries(env)
    report_env(plan)


def _optiscaler_proton(plan: LaunchPlan, dll: str, why: str) -> None:
    env = plan.env
    po = parse_opti_setting(dll)
    name = proton_optiscaler_pick(dll)
    env.setdefault(PROTON_OPTISCALER_ENV, "1")
    env.setdefault("PROTON_OPTISCALER_NAME", name)
    _NAGOLog.launch(
        ("[warn] optiscaler    " + why + " — using Proton's instead "
         "(Settings → Tools to install NAGO's). " if why else
         "optiscaler     Proton's copy (Edit → Display). ")
        + f"{PROTON_OPTISCALER_ENV}=1 as {env['PROTON_OPTISCALER_NAME']}; "
        "needs GE-Proton 11+ or Proton-CachyOS, and loads prefix-wide "
        "(launchers too).")
    build = env.get("PROTONPATH", "")
    if proton_supports_optiscaler(build) is False:
        _NAGOLog.launch(f"[warn] optiscaler    {Path(build).name} doesn't read "
                        f"{PROTON_OPTISCALER_ENV} — OptiScaler won't load. Use GE-Proton 11+ "
                        "or Proton-CachyOS, or set the game to NAGO's copy (Edit → Display).")
    skipped = [n for n, on in (
        ("loading through an ASI loader", po["method"] == "asi"),
        (f"{po['dll']} (not in Proton's package)",
         po["method"] == "dll" and po["dll"] not in PROTON_OPTISCALER_NAMES),
        ("OptiPatcher", po["patcher"])) if on]
    if skipped:
        _NAGOLog.launch("[warn] optiscaler    Proton's OptiScaler can't do: "
                        + ", ".join(skipped) + " — skipped.")


def _add_overrides(env: dict, names: list) -> None:
    """The names join your first n,b group ("dinput8=n,b" →
    "dinput8,winmm=n,b"), else a new group. Names your own WINEDLLOVERRIDES
    already covers stay as you set them."""
    wdo = env.get("WINEDLLOVERRIDES", "").strip()
    covered, _ = parse_dll_overrides(wdo)
    for n in builtin_overrides(wdo, [n for n in names if n != "d3dcompiler_47"]):
        _NAGOLog.launch(f"[warn] {n}.dll in the game folder won't load: your WINEDLLOVERRIDES "
                        "keeps Wine's own (Edit → Launch → Environment variables).")
    add = [n for n in names if n.lower() not in covered]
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


def _reshade(plan: LaunchPlan, opti_gen) -> None:
    """ReShade, linked in for this run (reshade.py). With NAGO's OptiScaler on
    it joins that run's files (opti_gen) and its cleanup."""
    env, game = plan.env, plan.game
    taken = "" if proton_supports_optiscaler(env.get("PROTONPATH", "")) is False else \
        proton_optiscaler_name(env)
    res = reshade_deploy(game, game.get("reshade") or "", env["WINEPREFIX"], opti_gen,
                         proton_opti=taken)
    if res is None:
        return
    _add_overrides(env, res["overrides"])
    for key, value in res["env"].items():
        env.setdefault(key, value)
    _NAGOLog.launch(f"reshade        WINEDLLOVERRIDES={env['WINEDLLOVERRIDES']}")
    _share_path(env, str(RESHADE_HOME))
    if opti_gen is None:
        optiscaler_cleanup_when_idle(game["id"], env["WINEPREFIX"], res["gen"])


def _optiscaler_nago(plan: LaunchPlan, dll: str) -> "int | None":
    """The run's number in the deployment record, None when nothing went in."""
    env, game = plan.env, plan.game
    res = optiscaler_deploy(game, dll, env["WINEPREFIX"])
    if res is None:
        return None
    _add_overrides(env, res["overrides"])
    _NAGOLog.launch(f"optiscaler     WINEDLLOVERRIDES={env['WINEDLLOVERRIDES']}")
    _share_path(env, str(OPTISCALER_HOME))
    # Waits for the prefix to go idle, so a failed start, a launcher
    # hand-off and a normal exit all end the same way.
    optiscaler_cleanup_when_idle(game["id"], env["WINEPREFIX"], res["gen"])
    return res["gen"]


def apply_overlays(plan: LaunchPlan) -> None:
    _mangohud_env(plan)
    _upscaler_env(plan)
    _wrappers(plan)


def _dxvk_config_cap(env: dict, rate: str) -> None:
    """Pass DXVK's cap through DXVK_CONFIG as well as DXVK_FRAME_RATE.

    DXVK 3.0 dropped DXVK_FRAME_RATE; the cap now lives only in its config
    (dxgi.maxFrameRate for D3D10/11, d3d9.maxFrameRate for D3D8/9).
    DXVK_CONFIG exists since 2.3 and DXVK_FRAME_RATE until 2.7, so setting
    both covers every DXVK a Proton build ships, and an old build ignores
    the one it doesn't know. NAGO can't tell which DXVK a build has without
    guessing, so it doesn't try. A maxFrameRate already in your DXVK_CONFIG
    wins; anything else in it is kept.
    """
    rate = rate.strip()
    if not rate.isdigit() or int(rate) <= 0:
        return
    cfg = env.get("DXVK_CONFIG", "").strip().rstrip(";").strip()
    # A D3D9 override says nothing about the D3D10/11 limit, and vice versa.
    keys = {item.split("=", 1)[0].strip().lower() for item in cfg.split(";") if "=" in item}
    missing = [f"{key} = {rate}" for key in ("dxgi.maxFrameRate", "d3d9.maxFrameRate")
               if key.lower() not in keys]
    if missing:
        env["DXVK_CONFIG"] = "; ".join(([cfg] if cfg else []) + missing)


def _apply_proton_limiter(plan: LaunchPlan, fps: int) -> bool:
    """Let the active DirectX translation layer enforce the selected limit."""
    game, env = plan.game, plan.env
    if (plan.runner.kind != "umu" or game.get("use_wined3d")
            or env.get("PROTON_USE_WINED3D") == "1"):
        return False

    # A value you typed (entry or global env) wins, like MANGOHUD=0 does for
    # MangoHud. Unlimited sets nothing: DXVK_FRAME_RATE=0 would also lift the
    # caps DXVK's own per-game profiles keep on games whose physics need them.
    typed = [k for k in ("DXVK_FRAME_RATE", "VKD3D_FRAME_RATE")
             if k in plan.typed_env or k in plan.global_env]
    if typed:
        _NAGOLog.launch(f"Proton FPS     kept your {', '.join(typed)}")
    for k in ("DXVK_FRAME_RATE", "VKD3D_FRAME_RATE"):
        if fps and k not in typed:
            env[k] = str(fps)
    _dxvk_config_cap(env, env.get("DXVK_FRAME_RATE", ""))
    _NAGOLog.launch(f"Proton FPS     DXVK / VKD3D-Proton: {fps or 'unlimited'}")
    return True


def _typed_mangohud_cap(plan: LaunchPlan) -> bool:
    cfg = plan.typed_env.get("MANGOHUD_CONFIG") or plan.global_env.get("MANGOHUD_CONFIG") or ""
    return any(t.strip().lower().startswith("fps_limit=") for t in cfg.split(","))


def _mangohud_env(plan: LaunchPlan) -> None:
    """Frame limiter (MangoHud or Proton) and Overlay switch (MangoHud's HUD)
    are separate choices. MangoHud loads for the overlay, or hidden when it is
    the limiter with the overlay off. Only one limiter ever runs: with Proton
    capping, MangoHud is started uncapped."""
    game, env = plan.game, plan.env
    if plan.gtype == "steam":       # Steam owns the launch: steam_opts covers it
        return
    fps = int(game.get("fps_limit", 0) or 0)
    limiter, overlay = fps_choice(game)
    nwjs = plan.runner.kind == "nwjs"
    proton_capping = False
    if limiter == FpsLimiter.PROTON:
        if overlay and not nwjs and _typed_mangohud_cap(plan):
            # Your MANGOHUD_CONFIG fps_limit is a cap of its own; a second
            # one in DXVK would fight it frame by frame.
            proton_capping = True
            _NAGOLog.launch("Proton FPS     skipped: your MANGOHUD_CONFIG sets fps_limit")
        else:
            proton_capping = _apply_proton_limiter(plan, fps)
    # Proton picked but unavailable here (WineD3D, System Wine, a native
    # runner): MangoHud takes the cap, as the Proton button's tooltip says.
    mh_caps = limiter == FpsLimiter.MANGOHUD or (limiter == FpsLimiter.PROTON
                                                 and not proton_capping)
    cap = fps if mh_caps else 0
    mh_user = (plan.typed_env.get("MANGOHUD") or plan.global_env.get("MANGOHUD") or "").strip()
    hidden = not overlay and cap > 0 and mh_user != "0"
    plan.mh_on = overlay or hidden
    if plan.mh_on and nwjs:
        _NAGOLog.launch("mangohud       skipped (not supported through NW.js)")
    if not plan.mh_on or nwjs:
        return
    env["MANGOHUD"] = "1"
    # cap 0 also starts a MangoHud.conf fps_limit list at unlimited, so the
    # overlay never adds a cap of its own on top of Proton's.
    _apply_mangohud_limit(plan, cap)
    if limiter == FpsLimiter.PROTON and proton_capping:
        _NAGOLog.launch("mangohud       overlay only (the frame limiter is Proton)")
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


def _apply_mangohud_limit(plan: LaunchPlan, fps: int) -> None:
    game, env = plan.game, plan.env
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

    # Draw the HUD at output resolution. Both processes keep their FPS
    # limits, including hidden caps when the MangoHud switch is off.
    plan.upscale_env = env.copy()
    if env.get("MANGOHUD") == "1":
        cfg = env.get("MANGOHUD_CONFIG") or "read_cfg"
        env["MANGOHUD_CONFIG"] = mangohud_add_no_display(cfg, force=True)


def _wrappers(plan: LaunchPlan) -> None:
    """Final order: gamescope … -- mangohud <game>.

    MANGOHUD=1 only reaches Vulkan games (it enables the implicit layer);
    OpenGL needs the `mangohud` wrapper's LD_PRELOAD. Inside gamescope so the
    HUD draws on the game, not on gamescope's surface."""
    game = plan.game
    if plan.mh_on and plan.runner.kind != "nwjs":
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
