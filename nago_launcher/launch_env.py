"""Build the environment for game switches, user overrides and prefix utilities."""

import os
from typing import TYPE_CHECKING

from .launch_options import (
    LEGACY_DX_ENV, LEGACY_DX_OFF_ENV, parse_env_vars, proton_display_env,
)
from .logs import _NAGOLog
from .prefix import (
    NAGO_MANAGED_ENV, apply_user_env, host_locale_available, no_wine_menu_entries, no_xalia,
)
from .runners import Runner
from .tools import build_umu_env

if TYPE_CHECKING:
    from .launch_build import LaunchPlan


def windows_env(runner: Runner, prefix: str, share_paths=(), *, maintenance=False) -> dict:
    """Winetricks and Winecfg need protonfixes. Ordinary executables skip it."""
    if runner.kind == "wine":
        return dict(os.environ, WINEPREFIX=prefix)
    if runner.kind != "umu":
        raise ValueError("A Wine or umu runner is required")
    return build_umu_env(os.environ, wineprefix=prefix, proton_path=runner.proton_arg,
                         extra_share_paths=[path for path in share_paths if path],
                         disable_protonfixes=not maintenance)


def prefix_tool_env(runner: Runner, prefix: str, raw_env: str, *, exe="", also_share=(),
                    peers=(), japanese=False) -> tuple[dict, list]:
    """Run File shares the install drive as well as the installer's drive.
    Maintenance uses the default verb and only runs on an idle prefix.
    Prefix tools use the entry's environment without global game overrides.
    """
    env = windows_env(runner, prefix, (exe, *also_share), maintenance=not exe)
    if exe and peers and runner.kind == "umu":
        env["PROTON_VERB"] = "runinprefix"
        _NAGOLog.launch(f"[run-in-prefix] prefix in use by {', '.join(peers)} "
                        "— PROTON_VERB=runinprefix")
    if japanese:
        env.update(prefix_locale(runner))
    blocked = apply_user_env(env, parse_env_vars(raw_env.strip()))
    no_wine_menu_entries(env)
    no_xalia(env)
    return env, blocked


def prefix_locale(runner: Runner) -> dict:
    # Proton discards LC_ALL unless HOST_LC_ALL asks it to pass the locale on.
    key = "LC_ALL" if runner.kind == "wine" else "HOST_LC_ALL"
    return {"LANG": "ja_JP.UTF-8", "LANGUAGE": "ja_JP", key: "ja_JP.UTF-8"}


def switch_env(plan: "LaunchPlan") -> None:
    """Fill plan.auto_env from the entry's switches. Proton-only variables are
    only set when Proton actually runs the game, so the launch log never lists
    variables that can't apply."""
    game, prep, e = plan.game, plan.prep, {}
    proton = plan.runner.kind == "umu"

    # Japanese locale. Proton only honours HOST_LC_ALL for a host locale.
    if game.get("vn_jp_locale"):
        e.update({"LANG": "ja_JP.UTF-8", "HOST_LC_ALL": "ja_JP.UTF-8", "LANGUAGE": "ja_JP"})
        # System Wine has no Proton script to turn HOST_LC_ALL into LC_ALL and
        # uses the host's locales, so set LC_ALL and warn if it isn't installed.
        if plan.runner.kind == "wine":
            e["LC_ALL"] = "ja_JP.UTF-8"
            if not host_locale_available("ja_JP.UTF-8"):
                _NAGOLog.launch("[warn] Japanese locale: ja_JP.UTF-8 isn't installed "
                                "on this system — System Wine will use your own "
                                "locale (Fedora: sudo dnf install glibc-langpack-ja)")
    if proton and game["game_type"] == "native":
        _NAGOLog.launch("runner         native entry has a Windows executable "
                        "— launching through Proton")

    if game.get("use_wined3d") and proton:
        e["PROTON_USE_WINED3D"] = "1"
    if game.get("use_wow64") and proton:
        e["PROTON_USE_WOW64"] = "1"
    if game.get("legacy_dx") and proton:
        e.update(LEGACY_DX_ENV if game["legacy_dx"] > 0 else LEGACY_DX_OFF_ENV)
    if game.get("sdl_input") and proton:
        e["PROTON_USE_SDL"] = "1"

    if proton:
        e.update(proton_display_env(
            gamescope=plan.gamescope_active,
            hdr=game.get("hdr_enabled") and not game.get("upscale_enabled")
                and (not plan.gamescope_active or prep["gamescope_hdr_ok"]),
            wayland=game.get("use_wayland") and not game.get("upscale_enabled"),
            user_wayland=bool({"PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND"}
                              & (plan.typed_env.keys() | plan.global_env.keys())),
        ))
        # FSR4 upgrade: always 1 (an old pinned version may be one Proton
        # refuses to fetch; a pin in the Env field still wins). Proton
        # Wineland's switch for the same thing is PROTON_UPSCALER_UPGRADE.
        if (game.get("fsr4_upgrade") or "").strip():
            e["PROTON_FSR4_UPGRADE"] = "1"
            e["PROTON_UPSCALER_UPGRADE"] = "1"
        # Sync: always explicit 1/0 so the launch log documents itself.
        # No esync: Proton 11 removed it. On Proton 10 and older it only runs
        # with ntsync and fsync both off, and PROTON_NO_ESYNC=1 in the Env
        # field still works there.
        # ntsync gets both conventions: PROTON_NO_NTSYNC (GE 10-10+, Proton 11)
        # and PROTON_USE_NTSYNC (GE 10-9). Each is inert where unread; don't
        # drop either based on a grep of current builds only.
        e["PROTON_NO_FSYNC"] = "1" if game.get("no_fsync") else "0"
        no_nt = bool(game.get("no_ntsync"))
        e["PROTON_NO_NTSYNC"] = "1" if no_nt else "0"
        e["PROTON_USE_NTSYNC"] = "0" if no_nt else "1"
        # GStreamer video decode: Proton-CachyOS reads FORCE_GST, GE-Proton 10
        # USE_GST. Nothing else reads either (proton_features.reads_gstreamer).
        if (game.get("video_decode_mode", "default") or "default") == "winegstreamer":
            e["PROTON_MEDIA_FORCE_GST"] = "1"
            e["PROTON_MEDIA_USE_GST"] = "1"

    # Only what differs from what you typed is NAGO's: a typed variable with
    # the same value stays yours.
    plan.auto_env = {k: v for k, v in e.items()
                     if k not in plan.typed_env or plan.typed_env[k] != v}


def apply_env_layers(plan: "LaunchPlan") -> None:
    """Apply switches, global settings and entry overrides in increasing priority."""
    env, auto = plan.env, plan.auto_env
    home_ok = plan.runner.kind in ("native", "nwjs")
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


def report_env(plan: "LaunchPlan") -> None:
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
    if plan.runner.kind == "umu":
        lc = (plan.typed_env.get("LC_ALL") or plan.global_env.get("LC_ALL") or "").strip()
        host = (plan.typed_env.get("HOST_LC_ALL") or plan.global_env.get("HOST_LC_ALL") or "").strip()
        if lc and not host and env.get("LC_ALL"):
            env["HOST_LC_ALL"] = env["LC_ALL"]
            _NAGOLog.launch(f"locale         HOST_LC_ALL={env['LC_ALL']} "
                            f"(mirrored from your LC_ALL — Proton ignores LC_ALL alone)")
