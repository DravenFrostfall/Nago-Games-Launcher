"""Find the fix a Proton build ships for a GOG or Epic game.

GE-Proton, UMU-Proton and Proton-CachyOS bundle protonfixes: one small script
per game, plus umu-database.csv, which turns a store's own ID into the ID the
scripts are named after. Both are read from the build the game will run on, so
there is no list to keep up to date and nothing to look up online.

Matched by store ID only. Guessing from the name could run another game's fix.
"""

import csv
import json
import os
from pathlib import Path
from typing import NamedTuple

from .logs import _NAGOLog
from .proton_features import _folder
from .stores import _heroic_library_paths, scan_install_dir_for_store


class Fix(NamedTuple):
    umu_id: str     # GAMEID for umu
    store: str      # STORE for umu
    title: str


def find_fix(game: dict, build: str) -> "Fix | None":
    """The fix `build` (a Proton folder or its script) has for this game."""
    root = _folder(build) / "protonfixes"
    if not build or not root.is_dir():      # Valve's Proton has none
        return None
    exe = game.get("exe_path") or ""
    found = scan_install_dir_for_store(exe, local_only=True)
    gog = (found["store_id"] if found["store"] == "gog" else "") or game.get("gog_id") or ""
    if gog:
        return _lookup(root, "gog", [gog])
    codes = _epic_app_names(exe)
    return _lookup(root, "egs", codes) if codes else None


def _lookup(root: Path, store: str, codes: list) -> "Fix | None":
    try:
        with open(root / "umu-database.csv", newline="", encoding="utf-8") as f:
            for row in csv.reader(f):       # title, store, the store's ID, umu ID, …
                if (len(row) > 3 and row[1] == store and row[2] in codes
                        and (root / f"gamefixes-{store}" / f"{row[3]}.py").is_file()):
                    return Fix(row[3], store, row[0])
    except (OSError, ValueError, csv.Error) as e:
        _NAGOLog.launch(f"[warn] protonfixes  couldn't read this build's list: {e}")
    return None


def _epic_app_names(exe: str) -> list:
    """Epic's ID for the game. DLC sits in the same folder with IDs of its
    own, so there can be several: only the game's is in the database."""
    names = []
    folder = Path(exe).parent
    for current in (folder, *folder.parents[:3]):       # as deep as the store scan goes
        for item in sorted((current / ".egstore").glob("*.mancpn")):
            try:
                names.append(json.loads(item.read_text(encoding="utf-8-sig"))["AppName"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if names:
            return names
    # Heroic and Legendary leave nothing in the game's folder. They keep a list.
    real = os.path.realpath(exe)
    heroic = _heroic_library_paths()
    for config in (heroic[0].parent / "legendary",
                   *(path / "legendaryConfig" / "legendary" for path in heroic)):
        try:
            installed = json.loads((config / "installed.json").read_text(encoding="utf-8"))
            for name, info in installed.items():
                path = info.get("install_path")
                if path and real.startswith(os.path.realpath(path).rstrip("/") + "/"):
                    names.append(name)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return names
