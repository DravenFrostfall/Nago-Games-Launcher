"""Shared compatibility flags and MangoHud configuration for Steam and direct launches."""

import re
import shlex


DEFAULT_DXVK_HUD = "fps,frametimes,scale=1.2,opacity=0.8"


# Legacy DirectX via Vulkan (Proton tab › Fixes). Direct3D 8 through DXVK, and
# DirectDraw / Direct3D 7 through D7VK — older games, many visual novels among
# them, where Wine's own OpenGL path stutters or draws wrong. Off by default
# except in GE-Proton 11-14+, which turned it on and reads only the NO_ names
# (proton_features.legacy_dx_by_default). Builds use different names for D7VK;
# each is inert on a build that doesn't read it (checked in the launch scripts,
# Dec 2026).
#
# games.legacy_dx: 0 = whatever the build does, 1 = on, -1 = off. A plain 0/1
# can't tell "never touched" from "switched off".
LEGACY_DX_ENV = {
    "PROTON_DXVK_D3D8": "1",     # all of them
    "PROTON_USE_D7VK": "1",      # GE-Proton up to 11-13
    "PROTON_D7VK_DDRAW": "1",    # Proton-CachyOS, Proton Wineland
}
LEGACY_DX_OFF_ENV = {
    "PROTON_NO_D8VK": "1",       # GE-Proton 11-14+
    "PROTON_NO_D7VK": "1",
}


# Always in the Shift+F1 cycle once NAGO sets a cap, after the user's own
# fps_limit list (or after unlimited when there is no list).
MANGOHUD_FPS_CYCLE_EXTRA = (240,)


def nago_fps_cycle(cycle: list | None) -> list[int]:
    """The user's fps_limit list (else [0], unlimited) plus
    MANGOHUD_FPS_CYCLE_EXTRA, de-duplicated, in that order."""
    out = list(cycle or [0])
    for v in MANGOHUD_FPS_CYCLE_EXTRA:
        if v not in out:
            out.append(v)
    return out


def mangohud_uncapped_config(existing_config: str, cycle: list | None) -> str:
    """MANGOHUD_CONFIG for "No FPS cap" with MangoHud on.

    Without it NAGO left MANGOHUD_CONFIG alone, so MangoHud started at the
    first value of the fps_limit list in your MangoHud.conf — "No FPS cap"
    with a config list like 60,144,0 ran capped at 60. This starts the list
    at 0 (unlimited) and keeps the rest of it after, so Shift+F1 still cycles
    through your caps. Left untouched when there's nothing to undo — no list,
    or one that already starts at 0 — and when MANGOHUD_CONFIG you set
    yourself carries an fps_limit (yours wins). read_cfg goes first
    so your config file still loads (see merge_mangohud_fps_limit)."""
    terms = [t.strip() for t in (existing_config or "").split(",") if t.strip()]
    if any(t.lower().startswith("fps_limit=") for t in terms):
        return existing_config or ""
    if not cycle or int(cycle[0] or 0) == 0:
        return existing_config or ""
    values = [0]
    for v in list(cycle) + list(MANGOHUD_FPS_CYCLE_EXTRA):   # as a chosen cap gets
        if v not in values:
            values.append(v)
    terms = [t for t in terms if t.lower() != "read_cfg"]
    terms.append("fps_limit=" + "+".join(str(v) for v in values))
    return ",".join(["read_cfg"] + terms)


# MangoHud with its HUD hidden: an FPS cap set while the MangoHud switch is
# off still applies. MangoHud is started with no_display=1 — it skips drawing
# (compute_swapchain_display returns early) while its frame limiter, called
# from the present hook, runs regardless. Right Shift+F12 shows the HUD.
_MH_NO_DISPLAY_RE = re.compile(r"(?:^|,)\s*no_display\b", re.IGNORECASE)


def mangohud_add_no_display(cfg: str, *, force: bool = False) -> str:
    """cfg with no_display=1 appended, unless it already says no_display
    (a value you typed yourself wins unless hiding the HUD in the captured game)."""
    if force and cfg:
        cfg = re.sub(r"(^|,)\s*no_display\s*=[^,]*", r"\1no_display=1", cfg,
                     flags=re.IGNORECASE)
    if _MH_NO_DISPLAY_RE.search(cfg or ""):
        return cfg
    return f"{cfg},no_display=1" if cfg else "no_display=1"


def merge_mangohud_fps_limit(existing_config: str, fps_limit: int,
                             cycle: list | None = None) -> str:
    """Merge a chosen FPS limit into an existing MANGOHUD_CONFIG string.

    MANGOHUD_CONFIG is a comma-separated list of MangoHud config terms
    (colors, stats, position, etc.), not a single value — overwriting it
    wholesale to set fps_limit would destroy anything else a per-game env
    field already configured. This preserves every other term and only ever
    touches the fps_limit= entry: any existing one is dropped and replaced
    with NAGO's chosen value, so the launcher's dropdown is always
    authoritative for FPS specifically without clobbering the rest.

    Critically, this always puts read_cfg FIRST in the result. Per MangoHud's
    own docs, read_cfg only has an effect as the literal first parameter of
    MANGOHUD_CONFIG — its presence tells MangoHud to also load the user's
    real config file (position, colors, font size, which stats show, etc.)
    and layer MANGOHUD_CONFIG on top. Without it, setting MANGOHUD_CONFIG at
    all makes MangoHud use ONLY those parameters and silently discard the
    config file entirely, which is why picking an FPS limit was visibly
    changing MangoHud's whole look — it wasn't a config change, it was the
    user's config being dropped in favor of MangoHud's compiled-in defaults.
    Any read_cfg already present in existing_config is deduped and moved to
    the front rather than left wherever it was (or duplicated).

    The chosen limit goes FIRST in a list, followed by the rest of the
    user's own fps_limit cycle, so Shift+F1 (toggle_fps_limit) still works:
    MangoHud only cycles when fps_limit holds two or more values, and a
    lone fps_limit=N replaced the config file's whole list. The rest comes
    from an fps_limit already in existing_config (a per-game env value
    outranks the file, as in MangoHud), else from `cycle` (the config
    file's list, see mangohud_fps_cycle), else 0 so Shift+F1 at least
    toggles between the cap and unlimited. List values are joined with '+',
    MangoHud's separator for lists inside MANGOHUD_CONFIG.

    fps_limit=0 means "no override" (the "Unlimited" dropdown choice, not
    a request to cap at 0 FPS) and returns existing_config unchanged — NAGO
    isn't touching MANGOHUD_CONFIG at all in that case, so there's nothing
    to protect the user's config file from.
    """
    if not fps_limit:
        return existing_config or ""
    terms = [t.strip() for t in (existing_config or "").split(",") if t.strip()]
    env_cycle: list[int] = []
    for t in terms:
        if t.lower().startswith("fps_limit="):
            env_cycle = []
            for part in t.split("=", 1)[1].split("+"):
                try:
                    env_cycle.append(max(0, int(part.strip())))
                except ValueError:
                    pass
    terms = [t for t in terms if not t.lower().startswith("fps_limit=")]
    terms = [t for t in terms if t.lower() != "read_cfg"]
    rest = env_cycle or list(cycle or []) or [0]
    values = [int(fps_limit)]
    for v in rest:
        if v not in values:
            values.append(v)
    terms.append("fps_limit=" + "+".join(str(v) for v in values))
    return ",".join(["read_cfg"] + terms)


def parse_launch_args(raw: str) -> list[str]:
    """Split a launch-arguments string into argv tokens.
    Uses shell-style splitting so quotes work: `-foo "bar baz"` → ['-foo', 'bar baz'].
    Returns [] for empty/None input. Falls back to whitespace split if shlex chokes
    (e.g. on unbalanced quotes in user input)."""
    s = (raw or "").strip()
    if not s:
        return []
    try:
        return shlex.split(s)
    except ValueError:
        return s.split()


def parse_env_vars(raw: str) -> dict:
    """Parse a string of `KEY=VALUE` pairs separated by whitespace into a dict.
    Uses shell-style splitting so values with spaces work when quoted:
    `FOO=bar BAZ="hello world"` → {'FOO': 'bar', 'BAZ': 'hello world'}.
    Tokens without '=' are skipped silently."""
    s = (raw or "").strip()
    if not s:
        return {}
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    out: dict[str, str] = {}
    for tok in tokens:
        if "=" not in tok:
            continue
        key, _, value = tok.partition("=")
        key = key.strip()
        if key:
            out[key] = value
    return out


def proton_display_env(*, gamescope: bool, hdr: bool, wayland: bool,
                       user_wayland: bool) -> dict:
    """Shared by local launches and the Steam launch-options generator."""
    env = {}
    if gamescope:
        # Gamescope owns HDR. Wine must draw into its XWayland surface.
        if hdr:
            env["DXVK_HDR"] = "1"
        # Wineland defaults to Wayland. Either explicit spelling takes
        # precedence, since a build may read both names in either order.
        if not user_wayland:
            env.update(PROTON_ENABLE_WAYLAND="0", PROTON_USE_WAYLAND="0")
    else:
        # Direct HDR also requires enabling the Wayland driver explicitly.
        if wayland or hdr:
            env.update(PROTON_ENABLE_WAYLAND="1", PROTON_USE_WAYLAND="1")
        if hdr:
            env.update(PROTON_ENABLE_HDR="1", PROTON_USE_HDR="1")
    return env
