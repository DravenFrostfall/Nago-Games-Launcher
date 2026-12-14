"""Steam launch-option parsing and generation. No widgets or Steam process handoff."""

import json
import re

from .launch_options import (
    LEGACY_DX_ENV, mangohud_add_no_display, mangohud_uncapped_config,
    merge_mangohud_fps_limit, nago_fps_cycle,
)


DEFAULTS = {
    "no_esync": 0, "no_fsync": 0, "ntsync": "",
    "wow64": 0, "legacy_dx": 0, "jp_locale": 0,
    "mangohud": 0, "fps_limit": 0,
    "gamescope": 0, "gs_w": "", "gs_h": "", "gs_r": "", "gs_probed": "",
    "hdr": 0,
    "fsr4_ver": "", "opti_dll": "",
    "env": "", "args": "",
}


def load_options(raw: str) -> tuple[dict, bool]:
    """Keep an absent profile distinct from deliberately blank size fields."""
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    options = {**DEFAULTS, **data}
    if "ntsync" not in data and data.get("no_ntsync"):
        options["ntsync"] = "off"
    # Old pinned FSR versions now correspond to the Auto switch.
    if options["fsr4_ver"]:
        options["fsr4_ver"] = "1"
    return options, bool(data)


def _tokens(text):
    return re.findall(r"""(?:[^\s"']+|"[^"]*"|'[^']*')+""", text)


def _split_prefix(text):
    """Move stray game arguments, preserving flags belonging to wrappers."""
    prefix, args = [], []
    wrapper = False
    for token in _tokens(text):
        if not wrapper and token.startswith(("-", "+")):
            args.append(token)
            continue
        if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", token):
            wrapper = True
        prefix.append(token)
    return prefix, args


def split_paste(env: str, args: str, *, in_env: bool):
    """Return both edited fields, or None for ordinary typing."""
    pieces = re.split(r"(?i)%command%", env if in_env else args, maxsplit=1)
    if len(pieces) == 1:
        return None
    prefix, moved = _split_prefix(pieces[0])
    moved.extend(_tokens(re.sub(r"(?i)%command%", " ", pieces[1])))
    if in_env:
        moved.extend(_tokens(args))
    else:
        prefix = _tokens(env) + prefix
    return " ".join(prefix), " ".join(moved)


def build_line(options: dict, fps_cycle) -> str:
    """Emit generated variables, user overrides, wrappers, one placeholder and arguments.

    fps_cycle reads the global MangoHud limits only if needed. Steam owns the
    executable path, so there is no per-executable file to look up here.
    """
    opts = {**DEFAULTS, **options}
    env: "list[str]" = []

    # Lift MANGOHUD_CONFIG out of the free-text env field so it can be
    # merged below instead of duplicated. Everything else in that field is
    # left byte-for-byte alone. Plain whitespace split, not shlex: rejoining
    # a shlex-split string would have to re-quote, and quotes in Steam's
    # launch-options field are exactly what we avoid emitting elsewhere.
    _extra = opts["env"].strip()
    _user_mh_cfg = ""
    if _extra and "MANGOHUD_CONFIG=" in _extra.upper():
        _kept = []
        for _tok in _extra.split():
            if _tok.upper().startswith("MANGOHUD_CONFIG="):
                _user_mh_cfg = _tok.split("=", 1)[1].strip("\"'")
            else:
                _kept.append(_tok)
        _extra = " ".join(_kept)

    prefix, _env_args = _split_prefix(_extra)
    _extra = " ".join(prefix)

    def _mh_cfg(existing: str, fps: int) -> str:
        """MANGOHUD_CONFIG with read_cfg guaranteed first.

        merge_mangohud_fps_limit already front-loads read_cfg, but it
        returns `existing` untouched when fps is 0 — correct at the launch
        path, where a 0 means NAGO isn't touching MANGOHUD_CONFIG at all.
        Here NAGO is the one emitting the variable either way, so the
        guarantee has to hold with no FPS limit set too."""
        # Steam knows the game's exe, NAGO doesn't here — the global
        # MangoHud.conf is the file to take the cycle list from.
        _cyc = fps_cycle()
        if not fps:
            # "No FPS cap": start unlimited even if MangoHud.conf's list
            # starts at a cap (mangohud_uncapped_config).
            existing = mangohud_uncapped_config(existing or "", _cyc)
        merged = merge_mangohud_fps_limit(
            existing or "", fps, nago_fps_cycle(_cyc))
        terms = [t.strip() for t in merged.split(",") if t.strip()]
        terms = [t for t in terms if t.lower() != "read_cfg"]
        return ",".join(["read_cfg"] + terms) if terms or existing else ""

    if opts["no_esync"]:
        env.append("PROTON_NO_ESYNC=1")
    if opts["no_fsync"]:
        env.append("PROTON_NO_FSYNC=1")
    _nt = opts["ntsync"] or ""
    if _nt == "on":
        env.append("PROTON_USE_NTSYNC=1")
    elif _nt == "off":
        env.append("PROTON_NO_NTSYNC=1")
        env.append("PROTON_USE_NTSYNC=0")
    if opts["wow64"]:
        env.append("PROTON_USE_WOW64=1")
    if opts["legacy_dx"]:
        env.extend(f"{k}={v}" for k, v in LEGACY_DX_ENV.items())
    if opts["jp_locale"]:
        # HOST_LC_ALL first: current Proton starts Wine with LC_ALL=C and
        # ignores a bare LANG from launch options, so LANG alone is a
        # no-op. LANG rides along for the non-Wine side of the container.
        env.append("HOST_LC_ALL=ja_JP.UTF-8")
        env.append("LANG=ja_JP.UTF-8")
    _gs_on = opts["gamescope"]
    _mh_wrap = False
    _fps = int(opts["fps_limit"] or 0)
    # Switch off with a cap: MangoHud hidden, for the cap only (same as
    # NAGO's own launches) — not if the Env box says MANGOHUD=0.
    _mh_hidden = (not opts["mangohud"] and _fps > 0
                  and not re.search(r"(?:^|\s)MANGOHUD=0(?:\s|$)", _extra))
    if opts["mangohud"] or _mh_hidden:
        # With Gamescope: `gamescope … -- mangohud %command%`, the same
        # order NAGO's own launches use. MANGOHUD=1 in front of gamescope
        # would put the HUD on gamescope's own surface instead.
        if _gs_on:
            _mh_wrap = True
        else:
            env.append("MANGOHUD=1")
        _cfg = _mh_cfg(_user_mh_cfg, _fps)
        if _mh_hidden:
            _cfg = mangohud_add_no_display(_cfg)
        if _cfg:
            env.append("MANGOHUD_CONFIG=" + _cfg)
            _user_mh_cfg = ""
    if opts["hdr"]:
        # Keep Steam's HDR flags aligned with launch_build.switch_env.
        if _gs_on:
            # Gamescope owns the pipeline. DXVK_HDR only — PROTON_ENABLE_HDR
            # implies the wine-wayland driver, which conflicts with running
            # under gamescope.
            env.append("DXVK_HDR=1")
        else:
            # Wayland route. PROTON_ENABLE_HDR does NOT bring the Wayland
            # driver up on its own despite GE's docs saying it should, so
            # PROTON_ENABLE_WAYLAND has to be set explicitly alongside it.
            # *_USE_* are second accepted spellings of the same two compat
            # flags, inert on builds that don't parse them.
            env.append("PROTON_ENABLE_WAYLAND=1")
            env.append("PROTON_USE_WAYLAND=1")
            env.append("PROTON_ENABLE_HDR=1")
            env.append("PROTON_USE_HDR=1")
    if _gs_on and not re.search(r"(?:^|\s)PROTON_(?:ENABLE|USE)_WAYLAND=", _extra):
        # Wine's Wayland driver off under gamescope — see the launch path
        # (Proton Wineland enables it by default). Skipped when the Env
        # box sets either spelling: the user's value wins.
        env.append("PROTON_ENABLE_WAYLAND=0")
        env.append("PROTON_USE_WAYLAND=0")

    _ver = opts["fsr4_ver"] or ""
    # An explicit FSR version replaces the generated switch in Steam launch options.
    if _ver and not re.search(r"(?:^|\s)PROTON_FSR4_UPGRADE=", _extra):
        env.append(f"PROTON_FSR4_UPGRADE={_ver}")
    # Wineland's name for the same request (see the launch path).
    if _ver and not re.search(r"(?:^|\s)PROTON_UPSCALER_UPGRADE=", _extra):
        env.append("PROTON_UPSCALER_UPGRADE=1")
    _dll = opts["opti_dll"]
    if _dll:
        env.append("PROTON_USE_OPTISCALER=1")
        # "auto" is a UI sentinel, never a value: omitting the name is the
        # point, so protonfixes falls back to its own dxgi.dll default.
        if _dll != "auto":
            env.append(f"PROTON_OPTISCALER_NAME={_dll}")

    # Typed MANGOHUD_CONFIG with the MangoHud box unticked: still emitted
    # through _mh_cfg, so read_cfg is present and the user's config file
    # survives. Cleared above when the MangoHud block already consumed it.
    if _user_mh_cfg:
        _cfg = _mh_cfg(_user_mh_cfg, 0)
        if _cfg:
            env.append("MANGOHUD_CONFIG=" + _cfg)

    # User's remaining pairs last so a duplicate of a generated var wins —
    # the shell applies the rightmost assignment.
    # %command% typed or pasted into the Env field (e.g. a whole launch
    # line pasted there) would put it in the output twice — NAGO adds the
    # one real %command% below. Case-insensitive: a pasted %COMMAND% is
    # the same slip.
    if _extra:
        _extra = re.sub(r"(?i)\s*%command%\s*", " ", _extra).strip()
    if _extra:
        env.append(_extra)

    parts = list(env)

    if _gs_on:
        _gs = ["gamescope"]
        for _flag, _value in (("-W", opts["gs_w"]), ("-H", opts["gs_h"]),
                               ("-r", opts["gs_r"])):
            _v = str(_value).strip()
            if _v.isdigit() and int(_v) > 0:
                _gs += [_flag, _v]
        _gs.append("-f")
        if opts["hdr"]:
            _gs.append("--hdr-enabled")
        _gs.append("--")
        parts += _gs

    if _mh_wrap:
        parts.append("mangohud")
    parts.append("%command%")

    _args = " ".join(_env_args + [opts["args"].strip()]).strip()
    if _args:
        # %command% must appear exactly once — Steam's substitution is
        # undefined with two, and a user pasting an existing launch-options
        # string into Args is the obvious way to end up with a second one.
        _args = re.sub(r"(?i)\s*%command%\s*", " ", _args).strip()
        if _args:
            parts.append(_args)

    return " ".join(p for p in parts if p)
