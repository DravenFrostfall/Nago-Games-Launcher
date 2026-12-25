"""Filesystem safeguards shared by manual and Ludusavi restore operations."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile

from .common import NAGO_SAVE_BACKUPS


def file_state(path):
    p = Path(path)
    if not p.is_absolute() or p.is_symlink():
        raise ValueError(f"Unsafe restore destination: {p}")
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    if not p.is_file():
        raise ValueError(f"Expected a save file at {p}")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@contextmanager
def rollback_files(files):
    """Snapshot all affected files before writing. Retain recovery data on rollback failure."""
    targets = [Path(p) for p in files]
    if not targets or len({p.resolve() for p in targets}) != len(targets):
        raise ValueError("Empty or overlapping restore targets.")
    root = NAGO_SAVE_BACKUPS / "recovery"
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=root))
    try:
        originals = {}
        for i, p in enumerate(targets):
            if file_state(p) is None:
                originals[str(p)] = None
            else:
                shutil.copy2(p, work / str(i))
                originals[str(p)] = str(i)
        # Its presence means saves may have been touched, so it has to be whole
        # on disk before the first one is (see interrupted_restores).
        listing = work / "files.json.new"
        with listing.open("w") as f:
            f.write(json.dumps(originals))
            f.flush()
            os.fsync(f.fileno())
        listing.replace(work / "files.json")
        try:
            yield
        except Exception:
            failed = []
            for name, saved in originals.items():
                p = Path(name)
                try:
                    if saved is None:
                        p.unlink(missing_ok=True)
                    else:
                        # Replace, never truncate a second time on a full disk.
                        atomic_copy(work / saved, p)
                except OSError:
                    failed.append(name)
            if failed:
                recovery = work
                work = None
                raise RuntimeError(f"Restore and rollback failed. Recovery files kept in {recovery}")
            raise
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def atomic_copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        shutil.copy2(src, temp)
        os.replace(temp, dst)
    finally:
        temp.unlink(missing_ok=True)


def interrupted_restores():
    """Safety copies left by a restore that was cut off (crash, power loss) or
    couldn't be undone. Call at startup only: a running restore has one too."""
    found = []
    try:
        folders = [p for p in (NAGO_SAVE_BACKUPS / "recovery").iterdir()
                   if p.is_dir() and not p.is_symlink()]
    except OSError:
        return found
    for work in folders:
        if (work / "files.json").is_file():
            found.append(work)
        else:
            # Cut off while making the copy: no save was touched yet.
            shutil.rmtree(work, ignore_errors=True)
    return sorted(found, key=lambda p: p.stat().st_mtime)


def restore_folders(work):
    """The folders an interrupted restore was writing to."""
    return sorted({str(Path(p).parent) for p in json.loads((work / "files.json").read_text())})


def put_back(work):
    """Return the saves from before an interrupted restore. Files it added stay:
    a save made since then could have the same name. [] or the paths that failed."""
    failed = []
    for name, saved in json.loads((work / "files.json").read_text()).items():
        if saved is None:
            continue
        p = Path(name)
        try:
            if not p.parent.is_dir() or Path(saved).name != saved:
                raise OSError("Folder not available")
            file_state(p)
            atomic_copy(work / saved, p)
        except (OSError, ValueError):
            failed.append(name)
    if not failed:
        shutil.rmtree(work, ignore_errors=True)
    return failed
