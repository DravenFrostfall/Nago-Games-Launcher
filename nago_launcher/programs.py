"""Windows process roles shared by imports, overlays, graphics and session tracking."""

# Store-launcher programs MangoHud's own built-in blacklist misses (checked
# against MangoHud's src/blacklist.cpp, Dec 2026: it already has EA app, Epic,
# GOG Galaxy, Battle.net, UplayWebCore and SocialClubHelper). Names are matched
# exactly, extension and case included, against the Windows exe name.
#
# Only the launchers actually installed in the game's prefix are listed:
# MangoHud copies each MANGOHUD_CONFIG value into a 256-byte buffer without a
# length check (overlay_params.cpp, parse_string), so the full list (~400
# characters) overflowed it — the tail was lost and spilled into the next
# setting ("Unknown option 'ing.exe+…'" in the game log).
# (label, folder under drive_c that marks it installed, exe names)
_MH_LAUNCHER_GROUPS = (
    ("Rockstar", "Program Files/Rockstar Games/Launcher",
     ("Launcher.exe", "LauncherPatcher.exe", "RockstarService.exe",
      "RockstarSteamHelper.exe")),
    ("Ubisoft", "Program Files (x86)/Ubisoft/Ubisoft Game Launcher",
     ("upc.exe", "UbisoftConnect.exe", "UbisoftGameLauncher.exe",
      "UbisoftGameLauncher64.exe", "UplayService.exe")),
    ("EA", "Program Files/Electronic Arts",
     ("EABackgroundService.exe", "EALocalHostSvc.exe", "Link2EA.exe")),
    ("Epic", "Program Files (x86)/Epic Games",
     ("EOSOverlayRenderer-Win64-Shipping.exe", "EOSOverlayRenderer-Win32-Shipping.exe")),
    ("GOG", "Program Files (x86)/GOG Galaxy",
     ("GalaxyClient Helper.exe", "GOG Galaxy Notifications Renderer.exe")),
)
# Web views several of those launchers draw their UI with: only listed when
# one of them is installed (a game could use one for its own menus).
_MH_WEBVIEWS = ("CefSharp.BrowserSubprocess.exe", "QtWebEngineProcess.exe")
MANGOHUD_LAUNCHER_BLACKLIST = tuple(n for g in _MH_LAUNCHER_GROUPS for n in g[2]) + _MH_WEBVIEWS


def launcher_kind(exe_path: str) -> str:
    """Which launcher a Utility's exe is, or '' when it isn't a known one."""
    path = (exe_path or "").replace("\\", "/").lower()
    name = path.rsplit("/", 1)[-1]
    if name == "galaxyclient.exe":
        return "gog"
    if name in ("upc.exe", "ubisoftconnect.exe", "uplay.exe", "ubisoftgamelauncher.exe"):
        return "ubisoft"
    # Launcher.exe is a common name: only Rockstar's folder makes it theirs.
    if "/rockstar games/" in path and name in ("launcher.exe", "launcherpatcher.exe"):
        return "rockstar"
    if name in ("eadesktop.exe", "ealauncher.exe", "origin.exe"):
        return "ea"
    if name in ("battle.net.exe", "battle.net launcher.exe"):
        return "battlenet"
    return ""


_HELPERS = {name.lower() for name in MANGOHUD_LAUNCHER_BLACKLIST} - {"launcher.exe"}
_HELPERS.update({
    "socialclubhelper.exe", "uplaywebcore.exe", "epicgameslauncher.exe",
    "epicwebhelper.exe", "steamwebhelper.exe", "gameoverlayui.exe",
    "explorer.exe", "winedevice.exe", "services.exe", "wineboot.exe",
})


def is_helper(path: str) -> bool:
    path = path.replace("\\", "/").lower()
    name = path.rsplit("/", 1)[-1]
    return (bool(launcher_kind(path)) or name in _HELPERS
            or (name == "agent.exe" and "/battle.net/" in path))


def windows_image(cmdline: bytes) -> str:
    """Match Wine DOS paths, including a loader followed by an executable."""
    args = cmdline.split(b"\0", 2)
    image = args[0].decode("utf-8", "replace").strip('"').lower()
    if image.rsplit("/", 1)[-1] in ("wine", "wine64", "wine-preloader", "wine64-preloader"):
        if len(args) < 2:
            return ""
        image = args[1].decode("utf-8", "replace").strip('"').lower()
        if image.startswith("/") and image.endswith(".exe"):
            return image
    image = image.replace("/", "\\")
    if image[1:3] != ":\\" or image[3:].startswith("windows\\"):
        return ""
    index = image.rfind(".exe")
    return image[:index + 4] if index >= 0 else image


# Diagnostic labels only. Recognising a helper must never turn it into a
# selectable Utility or an eligible termination target.
_LOG_FAMILIES = {exe.lower(): family for family, _, names in _MH_LAUNCHER_GROUPS
                 for exe in names if exe != "Launcher.exe"}
_LOG_FAMILIES.update({
    "socialclubhelper.exe": "Rockstar", "uplaywebcore.exe": "Ubisoft",
    "epicgameslauncher.exe": "Epic", "epicwebhelper.exe": "Epic",
    "steamwebhelper.exe": "Steam", "gameoverlayui.exe": "Steam",
})


def launcher_label(path: str) -> str:
    """Identify a store client or helper without guessing from generic names."""
    kind = launcher_kind(path)
    if kind:
        return {"rockstar": "Rockstar", "ubisoft": "Ubisoft", "ea": "EA",
                "battlenet": "Battle.net", "gog": "GOG"}.get(kind, kind)
    path = path.replace("\\", "/").lower()
    name = path.rsplit("/", 1)[-1]
    if name == "agent.exe" and "/battle.net/" in path:
        return "Battle.net"
    return _LOG_FAMILIES.get(name, "")
