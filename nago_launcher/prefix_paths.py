"""Filesystem layout shared by Wine, umu and Proton. No database or UI imports."""

import os
from pathlib import Path
import re
import stat


PENDING = ".pending"
PENDING_NAME = re.compile(r".+@tmp-[0-9a-f]{16}")


def prefix_directories(root: Path):
    """Include kept installations, never the staging directory itself."""
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name != PENDING:
                yield Path(entry.path)
            elif not Path(entry.path).is_mount():
                with os.scandir(entry.path) as children:
                    for child in children:
                        if PENDING_NAME.fullmatch(child.name) and child.is_dir(follow_symlinks=False):
                            yield Path(child.path)


def directory_identity(path):
    """Fingerprint a real directory, allowing links in its ancestors only."""
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        return None
    try:
        info = p.lstat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns


def wine_data_root(path) -> Path:
    """Locate drive_c and its sibling files without changing WINEPREFIX.

    Wine and umu use the top level, including umu's pfx -> . alias.
    Imported Proton prefixes can keep the Windows tree one level deeper.
    """
    base = Path(path)
    if not (base / "drive_c").is_dir() and (base / "pfx" / "drive_c").is_dir():
        return base / "pfx"
    return base


def is_wine_prefix(folder) -> bool:
    """Recognize the direct Wine markers for browsing and containment checks."""
    folder = Path(folder)
    return (folder / "drive_c").is_dir() and (folder / "system.reg").is_file()


def has_wine_layout(path, *, require_local=False) -> bool:
    """Recovery and deletion need real markers, never links to another prefix."""
    base = Path(path)
    if require_local and base.is_symlink():
        return False
    for folder in (base, base / "pfx"):
        if require_local and (folder.is_symlink() or (folder / "drive_c").is_symlink()
                              or (folder / "system.reg").is_symlink()):
            continue
        if is_wine_prefix(folder):
            return True
    return False


def remap_prefix_path(value, source, target) -> str:
    """Return a mapped absolute descendant or an empty string for other paths.

    Installers can report the physical path under a linked prefixes root.
    Resolve only the ancestor, since the source may have moved or been reused.
    """
    if not value or not source or not target:
        return ""
    old, path = Path(source), Path(value)
    if not old.is_absolute() or old == Path("/") or ".." in path.parts:
        return ""
    if not path.is_relative_to(old):
        old = Path(os.path.realpath(old.parent)) / old.name
        if not path.is_relative_to(old):
            return ""
    return str(Path(target) / path.relative_to(old))
