"""Display probing: gamescope resolution and HDR detection/commands."""

import os
import re
import shlex
import shutil
import subprocess
import threading
import time

from .logs import _NAGOLog


_DISPLAY_PROBE_TTL = 5.0          # seconds; long enough to collapse one launch's probes
_display_probe_cache: "dict[tuple, tuple[float, str]]" = {}
_display_probe_lock = threading.Lock()


def invalidate_display_probe():
    """Drop the cached display-tool output.

    Called from the Qt screen-change signals (monitor plugged/unplugged,
    resolution or refresh-rate change) and directly by NAGO after it changes
    display state itself — the HDR enable/disable bracket and the gamescope
    mode flip both mutate what these tools report.
    """
    with _display_probe_lock:
        _display_probe_cache.clear()


def _display_probe(cmd: "list[str]", *, strip_ansi: bool = False,
                   no_color: bool = False) -> str:
    """Run a display-query tool and return its stdout, cached briefly.

    Every launch could previously shell out to `kscreen-doctor -o` (or
    `gdctl show`) up to three times for the same unchanged text — once in
    _gamescope_resolution, once in _hdr_capable_connectors, once in
    _primary_scale_factor — each with a 3s timeout. With HDR + Gamescope both
    enabled that's the identical subprocess run repeatedly before the game
    even spawns.

    Only the RAW OUTPUT is shared. Each caller keeps its own parser: the three
    read different things out of the same text (active mode, HDR capability,
    scale factor), so merging the parsing would be a rewrite of launch-path
    code for no benefit. This is purely "don't run the same command twice".

    Cache is keyed on the exact argv, so the KDE and GNOME tools never collide.
    TTL is deliberately short — this is a de-duplicator for bursts within a
    single launch, not a long-lived store of display state. Combined with
    invalidate_display_probe() on screen changes, stale data isn't a
    realistic failure mode.

    Thread-safe: these run on background threads (see _hdr_commands' note on
    why it must not block the UI thread). Never raises — on failure it returns
    "" and does not cache, so the next caller retries rather than inheriting a
    failed probe.
    """
    key = tuple(cmd)
    now = time.monotonic()
    with _display_probe_lock:
        hit = _display_probe_cache.get(key)
        if hit is not None and (now - hit[0]) < _DISPLAY_PROBE_TTL:
            return hit[1]
    try:
        env = {**os.environ, "NO_COLOR": "1"} if no_color else None
        _r = subprocess.run(cmd, capture_output=True, text=True, timeout=3,
                            **({"env": env} if env is not None else {}))
        out = _r.stdout or ""
    except Exception as e:
        _NAGOLog.session(f"[warn] _display_probe {cmd[0]}: {e}")
        return ""
    if strip_ansi:
        out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    with _display_probe_lock:
        _display_probe_cache[key] = (time.monotonic(), out)
    return out


def _gamescope_resolution() -> tuple[int, int, int]:
    """
    Return (width, height, refresh) of the PRIMARY connected output for
    gamescope -W/-H/-r. Without -r, gamescope caps the nested session at 60Hz
    regardless of the real panel rate, so the rate must be read and passed.

    Routes through _hdr_tool_choice() so KDE uses kscreen-doctor and GNOME uses
    gdctl. The KDE branch parses `Output:` blocks with priority + active mode;
    the GNOME branch parses `gdctl show` and looks for the [current] mode
    marker. Falls back to (1920, 1080, 60) and logs a warning if detection
    fails. Refresh falls back to 60 if a mode is found but its rate isn't.
    """
    _use_ksd, _use_gdct = _hdr_tool_choice()
    try:
        if _use_ksd:
            _raw = _display_probe(["kscreen-doctor", "-o"],
                                  strip_ansi=True, no_color=True)
            # (priority, width, height, refresh) per enabled+connected output
            _candidates: list[tuple[int, int, int, int]] = []
            for _blk in re.split(r"(?=\bOutput:\s*\d+\b)", _raw):
                _blk = _blk.strip()
                if not _blk:
                    continue
                if "enabled" not in _blk.lower() or "connected" not in _blk.lower():
                    continue
                # Priority — kscreen-doctor uses 1 for primary, 2+ for others
                _pm = re.search(r"priority\s+(\d+)", _blk, re.IGNORECASE)
                _prio = int(_pm.group(1)) if _pm else 99
                _rate = 60
                _w = _h = None
                # Active mode: each mode token is "id:WxHx@rate" with the
                # current-mode flag ('*', optionally with preferred '!')
                # attached DIRECTLY to that token, e.g. "2:2560x1440@144.00*!".
                # All modes for an output share one "Modes:" line, often
                # grouped by resolution with multiple rates each — searching
                # loosely for "any '*' later in the line" (the old approach)
                # locks onto the FIRST WxH@rate token (typically the lowest
                # rate at native res) and is satisfied by an asterisk that
                # actually belongs to a later, different token. Tying the
                # flag to its own token fixes that.
                for _mm in re.finditer(r"(\d{3,5})x(\d{3,5})@([\d.]+)([!*]{0,2})", _blk):
                    if "*" in _mm.group(4):
                        _w, _h = int(_mm.group(1)), int(_mm.group(2))
                        _rate = round(float(_mm.group(3))) or 60
                        break
                if _w is None:
                    # Alternate: "size=WxH" on a line containing * — older/
                    # different kscreen-doctor output form, no rate to read.
                    _m = re.search(r"\*[^\n]*size=(\d{3,5})x(\d{3,5})", _blk)
                    if not _m:
                        _m = re.search(r"size=(\d{3,5})x(\d{3,5})[^\n]*\*", _blk)
                    if _m:
                        _w, _h = int(_m.group(1)), int(_m.group(2))
                if _w is not None:
                    _candidates.append((_prio, _w, _h, _rate))
            if _candidates:
                _candidates.sort()  # lowest priority first = primary
                return _candidates[0][1], _candidates[0][2], _candidates[0][3]
        elif _use_gdct:
            # gdctl show: each monitor block lists modes, the active one
            # marked with [current] (and usually also [preferred]). We don't
            # have a reliable cross-version "primary" marker, so the first
            # monitor's current mode wins — matches gdctl's display ordering.
            _gd_out = _display_probe(["gdctl", "show"])
            for _line in _gd_out.splitlines():
                if "[current" not in _line.lower():
                    continue
                _m = re.search(r"(\d{3,5})x(\d{3,5})", _line)
                if _m:
                    _rm = re.search(r"(\d{3,5})x(\d{3,5})@?\s*([\d.]+)", _line)
                    _rate = round(float(_rm.group(3))) if _rm and _rm.group(3) else 60
                    return int(_m.group(1)), int(_m.group(2)), (_rate or 60)
    except Exception:
        pass
    try:
        _NAGOLog.launch("[warn] gamescope resolution detection failed — falling back to 1920x1080@60")
    except Exception:
        pass
    return 1920, 1080, 60


def _hdr_tool_choice() -> tuple[bool, bool]:
    """Decide which HDR control tool to use based on desktop and PATH.

    Returns (use_ksd, use_gdct). Exactly one (or neither) is True.
    KDE/Plasma  → kscreen-doctor
    GNOME/Unity → gdctl
    Other DEs   → whichever tool is installed (kscreen-doctor preferred)
    """
    desktop  = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    is_kde   = "kde" in desktop or "plasma" in desktop
    is_gnome = "gnome" in desktop or "unity" in desktop
    # Don't search the whole PATH for a tool this desktop won't use.
    use_ksd = (is_kde or not is_gnome) and bool(shutil.which("kscreen-doctor"))
    use_gdct = (is_gnome or (not is_kde and not use_ksd)) and bool(shutil.which("gdctl"))
    return use_ksd, use_gdct


def _hdr_connector_states() -> "dict[str, dict]":
    """HDR-capable connectors and their CURRENT state, in display-tool order.

    Returns {connector: {"hdr": bool | None, "wcg": bool | None}}. True/False
    is what the tool reports right now; None means the tool didn't say (an
    older kscreen-doctor without a WCG field, or a gdctl build that doesn't
    print the colour mode). Incapable outputs are left out entirely.

    This is what lets the HDR bracket put the desktop back exactly as it was:
    a monitor that was already in HDR before the launch is left alone on both
    ends, and WCG is only turned off again on monitors where NAGO turned it
    on. Without it, launching an HDR game on an HDR desktop dropped the whole
    desktop to SDR when the game closed.

    Returns {} if no detection tool is available or nothing is HDR-capable.
    """
    use_ksd, use_gdct = _hdr_tool_choice()
    if not use_ksd and not use_gdct:
        return {}

    def _flag(txt: str, pattern: str) -> "bool | None":
        _m = re.search(pattern + r"\s*:\s*(enabled|disabled|incapable)", txt, re.IGNORECASE)
        if not _m:
            return None
        return _m.group(1).lower() == "enabled"

    states: "dict[str, dict]" = {}
    try:
        if use_ksd:
            _raw = _display_probe(["kscreen-doctor", "-o"],
                                  strip_ansi=True, no_color=True)
            for _blk in re.split(r"(?=\bOutput:\s*\d+\b)", _raw):
                _blk = _blk.strip()
                _m = re.match(r"Output:\s*\d+\s+(\S+)", _blk)
                if not _m or re.match(r"^[0-9a-f]{8}-", _m.group(1)):
                    continue
                _hdr_m = re.search(r"HDR:\s*(enabled|disabled|incapable)", _blk, re.IGNORECASE)
                if _hdr_m and _hdr_m.group(1).lower() != "incapable":
                    states[_m.group(1)] = {
                        "hdr": _hdr_m.group(1).lower() == "enabled",
                        # Plasma 6 prints "Wide Color Gamut: enabled"; older
                        # builds used "WCG:". Neither present → None.
                        "wcg": _flag(_blk, r"(?:Wide\s+Colou?r\s+Gamut|WCG)"),
                    }
        elif use_gdct:
            # gdctl 48+ groups output by "Monitor <conn>" blocks. The exact
            # capability marker format isn't stable across gdctl versions, so
            # try several positive signals in order before falling back to a
            # permissive "mentions HDR without explicit negation" check. Any
            # remaining false positives are made harmless by the per-command
            # `|| true` in _hdr_commands.
            _gd_out = _display_probe(["gdctl", "show"])
            _current: str | None = None
            _block_lines: list[str] = []
            _all_blocks: list[tuple[str, str]] = []
            for _line in _gd_out.splitlines():
                _m = re.search(r"Monitor\s+(\S+)", _line)
                if _m:
                    if _current is not None:
                        _all_blocks.append((_current, "\n".join(_block_lines)))
                    _current = _m.group(1)
                    _block_lines = [_line]
                else:
                    _block_lines.append(_line)
            if _current is not None:
                _all_blocks.append((_current, "\n".join(_block_lines)))
            for _con, _txt in _all_blocks:
                _l = _txt.lower()
                _capable = bool(
                    # 1. Explicit "HDR: <state>" marker (most reliable)
                    re.search(r"HDR\s*:\s*(supported|capable|yes|true|enabled|disabled)",
                              _txt, re.IGNORECASE)
                    # 2. Mentions bt2100 colorspace (HDR colour space)
                    or re.search(r"bt\.?2100", _txt, re.IGNORECASE)
                    # 3. Permissive fallback — HDR keyword without explicit negation
                    or ("hdr" in _l and "not supported" not in _l and "incapable" not in _l))
                if not _capable:
                    continue
                # Current colour mode, when this gdctl prints one. Only a
                # positive bt2100 reading counts as "already on" — anything
                # unreadable is treated as off, which is the old behaviour.
                _cm = re.search(r"colou?r[\s_-]*mode(?!s)\s*:?\s*\[?\s*([a-z0-9.]+)", _txt, re.IGNORECASE)
                _hdr_now = None
                if _cm:
                    _hdr_now = "2100" in _cm.group(1)
                states[_con] = {"hdr": _hdr_now, "wcg": None}
    except Exception:
        pass
    return states


def _hdr_capable_connectors() -> list[str]:
    """Return list of HDR-capable output connector names (e.g. 'DP-1', 'HDMI-A-1').

    Shared by the launch path and _hdr_scan_monitors (used in the dialog
    tooltip) so both agree on what's HDR-capable. Thin wrapper over
    _hdr_connector_states, which also reports each connector's current state.

    Returns [] if no detection tool is available or no HDR-capable outputs
    were found.
    """
    return list(_hdr_connector_states())


def _hdr_commands(monitor: str = "*", connectors: list[str] | None = None,
                  states: "dict[str, dict] | None" = None) -> tuple[str, str]:
    """
    Return (pre_cmd, post_cmd) to switch HDR on for a launch and put the
    displays back afterwards.

    The `monitor` parameter is legacy and ignored — connectors are always
    auto-detected. The DB column hdr_monitor still exists but is always "*"
    in new saves.

    `states` (from _hdr_connector_states) makes the pair state-aware, which is
    what the launch path passes:
      • a monitor already in HDR is left out of BOTH commands — NAGO didn't
        turn it on, so NAGO doesn't turn it off;
      • WCG is enabled only where it was off, and disabled afterwards only
        where NAGO enabled it.
    Without `states` (or with `connectors` only) every capable monitor is
    switched both ways, the old behaviour.

    kscreen-doctor takes every setting in ONE call, so all monitors and both
    HDR and WCG change in a single modeset (one black flash instead of two
    per monitor). If that combined call fails, each setting is retried on
    its own so one rejected argument can't cancel the rest.

    gdctl stays one call per monitor with `|| true`, so a non-HDR monitor
    that slipped through detection can't break the chain.

    KDE Plasma  → kscreen-doctor
    GNOME 48+   → gdctl
    Other DEs   → whichever tool is installed
    Missing tool or nothing to change → ("", "")
    """
    use_ksd, use_gdct = _hdr_tool_choice()
    if not use_ksd and not use_gdct:
        return "", ""

    if states is None:
        if connectors is None:
            connectors = _hdr_capable_connectors()
        states = {c: {"hdr": False, "wcg": None} for c in connectors}
    if not states:
        return "", ""

    pre_args:  list[str] = []
    post_args: list[str] = []
    for _con, _st in states.items():
        if _st.get("hdr"):
            continue   # already HDR before the launch — not NAGO's to touch
        _q = shlex.quote(_con)
        if use_ksd:
            pre_args.append(f"output.{_con}.hdr.enable")
            post_args.append(f"output.{_con}.hdr.disable")
            if not _st.get("wcg"):
                pre_args.append(f"output.{_con}.wcg.enable")
                post_args.append(f"output.{_con}.wcg.disable")
        else:
            pre_args.append(f"gdctl pref --monitor {_q} --color-mode bt2100 || true")
            post_args.append(f"gdctl pref --monitor {_q} --color-mode default || true")

    if not pre_args:
        return "", ""
    if use_ksd:
        def _ksd(args: list[str]) -> str:
            _qa = [shlex.quote(a) for a in args]
            _one = "kscreen-doctor " + " ".join(_qa)
            if len(_qa) == 1:
                return _one
            _each = " ; ".join(f"kscreen-doctor {a}" for a in _qa)
            return f"{_one} || {{ {_each} ; }}"
        return _ksd(pre_args), _ksd(post_args)
    return " ; ".join(pre_args), " ; ".join(post_args)


def _join_shell(*cmds: str) -> str:
    """Join shell command strings with ' ; ', skipping empty ones."""
    return " ; ".join(c for c in cmds if c and c.strip())


# Who currently relies on HDR being on: game id → the restore command that
# game's launch is responsible for ("" when every monitor was already in HDR
# and there's nothing of its own to undo). Module-level so the Library and
# Tools pages — two LibraryPage instances — share one view of the monitors.
#
# A holder is registered at the Play click (before prep switches anything)
# and released exactly once: on exit, on a Steam launch timeout, or when the
# launch is aborted. See LaunchController._release_hdr.
_HDR_HOLDERS: "dict[int, str]" = {}


# Cached result of probing whether the installed gamescope supports --hdr-enabled.
# gamescope added the flag in v3.13; older builds error out with "unrecognised
# option" and refuse to start. None = not probed yet; True/False = result.
_GAMESCOPE_HDR_SUPPORT_CACHE: bool | None = None


def gamescope_hdr_cached() -> bool:
    """A cached True or False needs no background probe."""
    return _GAMESCOPE_HDR_SUPPORT_CACHE is not None


def _gamescope_supports_hdr() -> bool:
    """Return True if the installed gamescope accepts --hdr-enabled.

    Probes once via `gamescope --help` and caches the result. Returns False if
    gamescope isn't installed, the probe fails, or the flag isn't in the help
    output. Cheap to call at every launch after the first.
    """
    global _GAMESCOPE_HDR_SUPPORT_CACHE
    if _GAMESCOPE_HDR_SUPPORT_CACHE is not None:
        return _GAMESCOPE_HDR_SUPPORT_CACHE
    if not shutil.which("gamescope"):
        _GAMESCOPE_HDR_SUPPORT_CACHE = False
        return False
    try:
        _r = subprocess.run(["gamescope", "--help"],
                            capture_output=True, text=True, timeout=3)
        # gamescope prints help to stderr on some versions, stdout on others.
        _haystack = (_r.stdout or "") + (_r.stderr or "")
        _GAMESCOPE_HDR_SUPPORT_CACHE = "--hdr-enabled" in _haystack
    except Exception:
        _GAMESCOPE_HDR_SUPPORT_CACHE = False
    return _GAMESCOPE_HDR_SUPPORT_CACHE
