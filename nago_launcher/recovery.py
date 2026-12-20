"""Local recovery copies made only at explicit destructive operations."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid

from .common import BUILD
from .logs import _NAGOLog

_LIMIT = 10
_LOCK = threading.Lock()
_FOLDER = re.compile(r"\d{8}T\d{12}Z-[a-z-]+-[0-9a-f]{12}")
_FILES = {"games.db", "config.json", "OptiScaler.ini"}


def _database(path):
    # A separate reader sees the last committed state, including WAL pages,
    # even while init_db has an uncommitted migration. Never copy a live DB file.
    def progress(status, remaining, total):
        if status in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED, including Python 3.10
            raise OSError("Database busy. Please retry.")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as src:
        if hasattr(src, "serialize"):
            with closing(sqlite3.connect(":memory:")) as dst:
                src.backup(dst, progress=progress)
                return dst.serialize()
        # Python 3.10 has backup() but no serialize(). Prefer RAM-backed scratch.
        with tempfile.TemporaryDirectory(dir="/dev/shm" if os.access("/dev/shm", os.W_OK) else None) as tmp:
            copy = Path(tmp) / "games.db"
            with closing(sqlite3.connect(copy)) as dst:
                src.backup(dst, progress=progress)
            return copy.read_bytes()


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _managed(folder):
    """Only rotate complete NAGO snapshots. Never recurse into unknown files."""
    if not _FOLDER.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
        return None
    try:
        children = list(folder.iterdir())
        if any(f.is_symlink() or not f.is_file() for f in children):
            return None
        meta = json.loads((folder / "metadata.json").read_bytes())
        if not isinstance(meta, dict) or meta.get("format") != "nago-recovery-1":
            return None
        hashes = meta.get("sha256")
        if (isinstance(hashes, dict) and hashes and hashes.keys() <= _FILES
                and {p.name for p in children} == set(hashes) | {"metadata.json"}):
            return meta
    except (OSError, ValueError):
        pass
    return None


def _matches(folder, hashes):
    return all(_hash((folder / name).read_bytes()) == digest for name, digest in hashes.items())


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(reason, *, name="", entry_id=None, ini=None):
    """Fail closed before removal. Reuse an intact identical copy without writing."""
    from . import config, db
    with _LOCK:
        try:
            files = {}
            if db.DB_PATH.is_file() or reason not in ("reset-settings", "reset-optiscaler"):
                files["games.db"] = _database(db.DB_PATH.absolute())
            try:
                files["config.json"] = config.CFG_PATH.read_bytes()
            except FileNotFoundError:
                pass  # A new profile can still be using in-memory defaults.
            if ini is not None:
                files["OptiScaler.ini"] = ini.read_bytes()
            if not files:
                return
            root = db.DB_PATH.parent / "recovery"
            if root.is_symlink():
                raise OSError("Recovery folder is a symbolic link")
            root.mkdir(mode=0o700, exist_ok=True)
            hashes = {key: _hash(data) for key, data in files.items()}
            previous = [(p, meta) for p in sorted(root.iterdir()) if (meta := _managed(p))]
            if previous:
                last, meta = previous[-1]
                if (meta["sha256"] == hashes and (ini is None or meta.get("entry_id") == entry_id)
                        and _matches(last, hashes)):
                    return last
            now = datetime.now(timezone.utc)
            dest = root / f"{now:%Y%m%dT%H%M%S%f}Z-{reason}-{uuid.uuid4().hex[:12]}"
            metadata = dict(format="nago-recovery-1", created=now.isoformat(), build=BUILD,
                            reason=reason, name=name, entry_id=entry_id, sha256=hashes)
            stage = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
            try:
                files["metadata.json"] = json.dumps(metadata, indent=2).encode()
                for key, data in files.items():
                    with (stage / key).open("xb") as f:
                        os.fchmod(f.fileno(), 0o600)
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                if (not _matches(stage, hashes)
                        or json.loads((stage / "metadata.json").read_bytes()) != metadata):
                    raise OSError("Snapshot verification failed")
                if "games.db" in files:
                    uri = (stage / "games.db").as_uri() + "?immutable=1"
                    with closing(sqlite3.connect(uri, uri=True)) as check:
                        if check.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                            raise OSError("Database integrity check failed")
                _sync_dir(stage)
                stage.rename(dest)
                _sync_dir(root)
            finally:
                if stage.exists():
                    shutil.rmtree(stage, ignore_errors=True)
            for old, _ in previous[:max(0, len(previous) + 1 - _LIMIT)]:
                try:
                    for child in (old / key for key in (*_FILES, "metadata.json")):
                        child.unlink(missing_ok=True)
                    old.rmdir()
                except OSError as exc:
                    _NAGOLog.session(f"[recovery] Could not rotate {old}: {exc}")
            return dest
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise OSError(f"Could not save a NAGO recovery copy. {exc}") from exc
