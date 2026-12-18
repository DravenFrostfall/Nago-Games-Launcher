"""Per-entry preferences and availability rules, independent of Qt."""

from dataclasses import dataclass
from enum import IntEnum
import re


class FpsLimiter(IntEnum):
    """Who caps the frame rate. The Overlay switch (MangoHud's HUD) is separate.
    There is no Off: "No FPS cap" in the Limit dropdown is off. 0 is never
    saved for a game NAGO launches (startup turns an old 0 into MangoHud with
    no cap), and reads as MangoHud if met."""
    MANGOHUD = 1
    PROTON = 2


_WINDOWS = ("proton", "gog")


def legacy_fps_settings(game, *, mangohud_installed: bool, global_env=()) -> tuple:
    """(limiter, overlay, env_vars) for a row saved before the limiter/overlay split.

    The old single Overlay control was Off / MangoHud / Proton:
      MangoHud          -> MangoHud limiter, overlay on
      Off               -> MangoHud limiter, overlay off (with a cap MangoHud
                           ran hidden; without one nothing changes)
      Proton            -> Proton limiter. Its HUD was DXVK's: NAGO's default
                           token at the front of env_vars (dxvk_hud_auto=1),
                           or added at launch for rows older than that (NULL).
                           Where that default HUD showed, MangoHud's overlay
                           takes over and NAGO's token is removed. Without
                           MangoHud the token stays (and NULL rows get it
                           written), so the HUD you had doesn't disappear. A
                           DXVK_HUD you typed, set globally, or deleted
                           (dxvk_hud_auto=0) is left exactly as it was.
    """
    from .launch_options import DEFAULT_DXVK_HUD, parse_env_vars
    kind = game.get("game_type")
    env = (game.get("env_vars") or "").strip()
    if kind == "steam":
        return FpsLimiter.MANGOHUD, False, env
    if game.get("proton_fps") and kind in _WINDOWS:
        token = "DXVK_HUD=" + DEFAULT_DXVK_HUD
        auto = game.get("dxvk_hud_auto")
        typed = "DXVK_HUD" in parse_env_vars(env) or "DXVK_HUD" in global_env
        # NAGO only ever wrote its token first; anywhere else it's yours.
        at_front = env.split(maxsplit=1)[:1] == [token]
        default_hud = (auto == 1 and at_front) or (auto is None and not typed)
        overlay = default_hud and mangohud_installed
        if overlay and at_front and auto == 1:
            env = env[len(token):].lstrip()
        elif default_hud and not mangohud_installed and auto is None:
            env = (token + " " + env).rstrip()
        return FpsLimiter.PROTON, overlay, env
    return FpsLimiter.MANGOHUD, bool(game.get("mangohud_enabled")), env


def fps_choice(game) -> tuple:
    """(limiter, overlay) as saved. A row the startup migration hasn't
    converted yet (fps_limiter NULL) reads its old columns."""
    value = game.get("fps_limiter")
    if value is None:
        import shutil
        limiter, overlay, _env = legacy_fps_settings(
            game, mangohud_installed=bool(shutil.which("mangohud")))
        return limiter, overlay
    try:
        limiter = FpsLimiter(int(value))
    except (TypeError, ValueError):
        limiter = FpsLimiter.MANGOHUD
    return limiter, bool(game.get("fps_overlay"))


@dataclass(frozen=True)
class DisplayState:
    wayland: bool
    wayland_enabled: bool
    hdr_enabled: bool
    gamescope_enabled: bool
    proton_options_enabled: bool
    hdr: bool
    gamescope: bool
    blocked_by_upscale: bool
    requires_wayland: bool


@dataclass
class DisplayPreferences:
    """User choices survive temporary restrictions and missing executables."""

    wayland: bool
    hdr: bool
    gamescope: bool
    upscale: bool
    fps_limiter: FpsLimiter
    overlay: bool

    @classmethod
    def from_game(cls, game: dict):
        limiter, overlay = fps_choice(game)
        return cls(wayland=bool(game.get("use_wayland")),
                   hdr=bool(game.get("hdr_enabled")),
                   gamescope=bool(game.get("gamescope_enabled")),
                   upscale=bool(game.get("upscale_enabled")),
                   fps_limiter=limiter, overlay=overlay)

    def resolve(self, kind: str, *, gamescope_installed: bool, upscale_installed: bool,
                system_wine: bool) -> DisplayState:
        windows = kind in ("proton", "gog")
        # AI capture requires XWayland. With Gamescope, the compositor
        # handles HDR and the game does not need native Wayland.
        blocked = windows and self.upscale and upscale_installed
        gamescope = self.gamescope and gamescope_installed and not blocked
        hdr = self.hdr and not blocked
        forced = windows and hdr and not gamescope
        return DisplayState(
            wayland=(self.wayland or forced) and not blocked,
            wayland_enabled=windows and not blocked and not forced,
            hdr=hdr, gamescope=gamescope,
            hdr_enabled=not system_wine and not blocked,
            gamescope_enabled=gamescope_installed and not blocked,
            proton_options_enabled=windows and not system_wine,
            blocked_by_upscale=blocked, requires_wayland=forced,
        )

    def saved_fields(self, kind: str) -> dict:
        # Steam owns the launch command. NAGO still switches the monitor.
        direct = kind != "steam"
        return {
            "use_wayland": int(self.wayland),
            "hdr_enabled": int(self.hdr),
            "gamescope_enabled": int(direct and self.gamescope),
            "upscale_enabled": int(direct and self.upscale),
            # A Proton choice is kept on other runners (launch falls back to
            # MangoHud's cap there), so switching type back doesn't lose it.
            "fps_limiter": int(self.fps_limiter if direct else FpsLimiter.MANGOHUD),
            "fps_overlay": int(direct and self.overlay),
            # Old columns, kept in step so an older build reads something close.
            "mangohud_enabled": int(direct and self.overlay),
            "proton_fps": int(kind in _WINDOWS and self.fps_limiter == FpsLimiter.PROTON),
        }


def crop_value(fields) -> str:
    values = []
    for field in fields:
        try:
            values.append(max(0, int(field.strip() or 0)))
        except ValueError:
            values.append(0)
    return ",".join(map(str, values)) if any(values) else ""


def clean_game_env(text: str) -> str:
    """Remove only the full Japanese locale triplet written by old builds."""
    text = text.strip()
    legacy = ("LANG=ja_JP.UTF-8", "LC_ALL=ja_JP.UTF-8", "LANGUAGE=ja_JP")
    if set(legacy).issubset(text.split()):
        for token in legacy:
            text = re.sub(r"(?:^|\s)" + re.escape(token) + r"(?=\s|$)", " ", text).strip()
    return text


def store_url(text: str) -> str:
    url = text.strip()
    return "https://" + url if url and "://" not in url else url


def auto_backup_available(*, ludusavi: bool, installed: bool, title: str,
                          confirmed: bool, has_paths: bool, checked: bool) -> bool:
    """An existing selection can be turned off even if its sources changed."""
    if ludusavi:
        return installed and (checked or bool(title and confirmed))
    return checked or has_paths
