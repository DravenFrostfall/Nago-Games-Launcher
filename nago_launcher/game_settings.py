"""Per-entry preferences and availability rules, independent of Qt."""

from dataclasses import dataclass
from enum import IntEnum
import re


class FpsMode(IntEnum):
    OFF = 0
    MANGOHUD = 1
    PROTON = 2

    @classmethod
    def from_game(cls, game):
        # Older entries could have both switches on. Proton owned the cap.
        if game.get("proton_fps") and game.get("game_type") in ("proton", "gog"):
            return cls.PROTON
        return cls.MANGOHUD if game.get("mangohud_enabled") else cls.OFF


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
    fps_mode: FpsMode

    @classmethod
    def from_game(cls, game: dict):
        return cls(wayland=bool(game.get("use_wayland")),
                   hdr=bool(game.get("hdr_enabled")),
                   gamescope=bool(game.get("gamescope_enabled")),
                   upscale=bool(game.get("upscale_enabled")),
                   fps_mode=FpsMode.from_game(game))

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
            "mangohud_enabled": int(direct and self.fps_mode == FpsMode.MANGOHUD),
            "proton_fps": int(kind in ("proton", "gog") and self.fps_mode == FpsMode.PROTON),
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
