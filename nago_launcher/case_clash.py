"""Names in a game folder that differ only by upper/lowercase.

Windows treats `BepInEx` and `BepinEx` as one folder; Linux keeps two. Wine
opens the exact spelling a game asks for, so whatever sits in the other copy
is never loaded — usually a mod archive unpacked on the Linux side that
spells a folder differently. Read-only: this lists the pairs, it never moves
or deletes anything. Run off the UI thread (a big modded folder is tens of
thousands of entries).
"""
import os
import time
from pathlib import Path

# Exe folders that are rarely the game's top folder: bin\x64\game.exe,
# Game\Binaries\Win64\game.exe. Walk up past them so the mods next to the
# game's data get checked too.
_BIN_DIRS = {"bin", "bin32", "bin64", "binaries", "x64", "x86", "win32",
             "win64", "_retail_", "system", "system32"}

# A wrongly set exe (e.g. one in the home folder) must not walk the disk.
_MAX_ENTRIES = 400_000
_MAX_SECS = 15.0


def game_root(exe_path: str) -> "Path | None":
    """The folder to check: the exe's folder, or above it while that is a
    bin/x64-style folder (at most three steps). None for no real folder, or
    one too broad to walk (/, the home folder, a mount point's root)."""
    if not exe_path:
        return None
    p = Path(exe_path).parent
    for _ in range(3):
        if p.name.lower() in _BIN_DIRS and p.parent != p:
            p = p.parent
        else:
            break
    try:
        if not p.is_dir():
            return None
        home = Path.home()
        if p == Path(p.anchor) or p == home or p == home.parent or os.path.ismount(p):
            return None
    except OSError:
        return None
    return p


def find_clashes(root: Path) -> dict:
    """Walk root (symlinks not followed). Returns
    {"pairs": [(rel_dir, [names…], [is_dir…])…], "entries": n,
     "secs": s, "partial": bool} — partial when a limit stopped the walk."""
    t0 = time.monotonic()
    pairs = []
    entries = 0
    partial = False
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                items = list(it)
        except OSError:
            continue
        entries += len(items)
        groups = {}
        for e in items:
            groups.setdefault(e.name.casefold(), []).append(e)
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
            except OSError:
                pass
        for grp in groups.values():
            if len(grp) > 1:
                grp.sort(key=lambda e: e.name)
                rel = os.path.relpath(d, root)
                pairs.append((rel, [e.name for e in grp],
                              [_is_dir(e) for e in grp]))
        if entries > _MAX_ENTRIES or time.monotonic() - t0 > _MAX_SECS:
            partial = bool(stack)
            break
    pairs.sort(key=lambda p: (p[0].casefold(), p[1][0].casefold()))
    return {"pairs": pairs, "entries": entries,
            "secs": time.monotonic() - t0, "partial": partial}


def _is_dir(e) -> bool:
    try:
        return e.is_dir(follow_symlinks=False)
    except OSError:
        return False


def log_lines(root: Path, res: dict) -> list:
    """The Logs › Game block, one line per clash, folders marked with /."""
    out = ["Windows sees each line as one name; Wine only uses one of them.",
           f"Game folder: {root}"]
    for rel, names, dirs in res["pairs"]:
        shown = "   ".join(n + ("/" if d else "") for n, d in zip(names, dirs))
        where = "(top folder)" if rel == "." else rel + "/"
        out.append(f"  {shown}      in {where}")
    if res["partial"]:
        out.append(f"  … stopped after {res['entries']:,} entries — the folder is too big to check fully")
    return out


def status_line(game_name: str, res: dict) -> str:
    """One line for the status bar."""
    pairs = res["pairs"]
    if len(pairs) == 1:
        _rel, names, dirs = pairs[0]
        kind = ("folder" if all(dirs) else "file" if not any(dirs) else "name")
        return (f"{game_name}: {names[1]} and {names[0]} are one {kind} on Windows, "
                f"two here — the game only sees one. See Logs › Game")
    return (f"{game_name}: {len(pairs)} duplicate names (only upper/lowercase differs) — "
            f"the game only sees one of each. See Logs › Game")
