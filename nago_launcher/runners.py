"""Runner selection shared by launch preparation, execution and prefix tools."""

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .common import _util
from .config import get_setting
from .gog import SYSTEM_WINE_SENTINEL
from .icons import WINDOWS_EXE_EXTS
from .prefix import find_umu_run
from .proton import resolve_proton_value, umu_proton_arg
from .stores import nwjs_runtime_ok


class LaunchAbort(Exception):
    """A launch that can't go ahead. title/text are shown to the user."""
    def __init__(self, title: str, text: str):
        super().__init__(text)
        self.title, self.text = title, text


@dataclass(frozen=True)
class Runner:
    kind: Literal["steam", "nwjs", "native", "wine", "umu"]
    binary: str
    selection: str = ""
    proton_arg: str = ""
    fallback_note: str = ""


def configured_proton(game: dict, config: dict) -> str:
    return game.get("proton_path") or get_setting("default_proton", config)


def windows_runner(value: str, config: dict, *, preflight=False) -> Runner:
    # Preflight checks availability before display changes or hooks. Leave
    # filesystem scans for a deleted pin until we build the actual command.
    value = (value or "").strip()
    note = ""
    if not preflight:
        value, note = resolve_proton_value(value, config)
    if value == SYSTEM_WINE_SENTINEL:
        # The selector needs a version label. Execution only needs the path.
        wine = shutil.which("wine")
        if not wine:
            raise LaunchAbort(
                "System Wine Not Found",
                f"This {_util} is set to launch with System Wine, but no "
                "'wine' binary was found on PATH.\n\n"
                "Install Wine via your package manager, or edit this "
                f"{_util} and pick a Proton build instead.")
        return Runner("wine", wine, value, "system wine", note)
    umu = find_umu_run()
    if not umu:
        raise LaunchAbort(
            "umu-launcher Not Found",
            "umu-launcher is required to launch Proton games but 'umu-run' isn't installed.\n\n"
            "Install it from Settings → umu-launcher.")
    return Runner("umu", umu, value, "" if preflight else umu_proton_arg(value), note)


def nwjs_path(game: dict, config: dict) -> str:
    if game.get("game_type") != "steam" and game.get("use_nwjs"):
        path = (get_setting("nwjs_path", config) or "").strip()
        if nwjs_runtime_ok(path):
            return path
    return ""


def game_runner(game: dict, config: dict, nwjs: str, *, preflight=False) -> Runner:
    exe = game.get("exe_path") or ""
    if game["game_type"] == "steam":
        if not exe.strip():
            raise LaunchAbort("No Steam Game",
                              "This entry has no Steam appid stored. Edit the game and pick one.")
        steam = shutil.which("steam") or shutil.which("steam-runtime")
        if steam or shutil.which("xdg-open"):
            return Runner("steam", steam or "xdg-open")
        raise LaunchAbort("Steam Not Found",
                          "Couldn't find the steam command on your PATH. "
                          "Make sure Steam is installed and accessible.")
    if nwjs:
        return Runner("nwjs", nwjs)
    # Old native entries and games with a missing NW.js runtime can still
    # point at Windows executables. They must go through a Windows runner.
    if game["game_type"] == "native" and Path(exe).suffix.lower() not in WINDOWS_EXE_EXTS:
        return Runner("native", exe)
    return windows_runner(configured_proton(game, config), config, preflight=preflight)
