"""Licenses: the folder beside nago.py that holds every third-party license.

Shipped in the repo: Inter-OFL.txt and Phosphor-MIT.txt (the two fonts NAGO
bundles). NAGO's own license is LICENSE beside nago.py, outside this folder,
where GitHub looks for it.

Tools NAGO downloads put their license here too: right after a tool is
installed or updated, and at every start for any installed tool whose
license is missing (so a NAGO update that replaced the folder heals itself).
A license that can't be fetched never blocks the tool; it's only logged.
"""

import threading

from .assets import APP_DIR
from .common import _requests
from .logs import _NAGOLog

LICENSES_DIR = APP_DIR / "licenses"

_RAW = "https://raw.githubusercontent.com/"


def _tools() -> list:
    """(file name, installed?, license URL) for each tool NAGO downloads."""
    from .common import LUDUSAVI_BIN, UMU_BIN, WINETRICKS_BIN
    from .gog import COMET_BIN
    from .optiscaler import asi_loader_file, optipatcher_file, optiscaler_installed_dir
    from .reshade import get_reshade_version
    return [
        ("umu-launcher.txt", lambda: UMU_BIN.is_file(),
         _RAW + "Open-Wine-Components/umu-launcher/main/LICENSE"),
        ("Winetricks.txt", lambda: WINETRICKS_BIN.is_file(),
         _RAW + "Winetricks/winetricks/master/COPYING"),
        ("Ludusavi.txt", lambda: LUDUSAVI_BIN.is_file(),
         _RAW + "mtkennerly/ludusavi/master/LICENSE"),
        ("OptiScaler.txt", lambda: optiscaler_installed_dir() is not None,
         _RAW + "optiscaler/OptiScaler/master/LICENSE"),
        ("OptiPatcher.txt", lambda: optipatcher_file() is not None,
         _RAW + "optiscaler/OptiPatcher/main/LICENSE"),
        ("ReShade.txt", lambda: bool(get_reshade_version()),
         _RAW + "crosire/reshade/main/LICENSE.md"),
        ("SweetFX.txt", lambda: bool(get_reshade_version()),
         _RAW + "CeeJayDK/SweetFX/master/LICENSE"),
        ("Ultimate-ASI-Loader.txt", lambda: asi_loader_file() is not None,
         _RAW + "ThirteenAG/Ultimate-ASI-Loader/master/license"),
        ("comet.txt", lambda: COMET_BIN.is_file(),
         _RAW + "imLinguin/comet/main/LICENSE"),
    ]


_lock = threading.Lock()


def _fetch_missing() -> None:
    with _lock:
        try:
            tools = _tools()
        except Exception as e:
            _NAGOLog.session(f"[licenses] tool list failed: {e}")
            return
        for name, installed, url in tools:
            dest = LICENSES_DIR / name
            try:
                if dest.is_file() or not installed():
                    continue
                r = _requests().get(url, timeout=20)
                r.raise_for_status()
                if not r.text.strip():
                    raise ValueError("empty file")
                LICENSES_DIR.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(".part")
                tmp.write_text(r.text, encoding="utf-8")
                tmp.replace(dest)
                _NAGOLog.session(f"[licenses] saved {dest}")
            except Exception as e:
                _NAGOLog.session(f"[licenses] couldn't save {name}: {e}")


def ensure_tool_licenses() -> None:
    """Fetch, in the background, the license of every installed tool that
    doesn't have one in the licenses folder yet."""
    threading.Thread(target=_fetch_missing, name="nago-licenses", daemon=True).start()
