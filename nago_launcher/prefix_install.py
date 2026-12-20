"""Unsaved installer prefixes and crash recovery for Add Game and Add Tool."""

import os
from pathlib import Path
import secrets
import sqlite3

from .db import db_insert_game
from .prefix_paths import PENDING, PENDING_NAME, directory_identity, remap_prefix_path
from .logs import _NAGOLog
from .prefix_recovery import available, fresh_prefix, prefix_claims
from .prefix import (
    PREFIXES_PATH, derive_prefix_path, get_prefixes_root, prefix_in_use_reason, slugify,
)


def create_pending_prefix(name: str) -> Path:
    root = get_prefixes_root()
    if root == PREFIXES_PATH:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise OSError(f"The prefixes folder isn't available. Check that the drive is mounted.\n{root}")
    pending = root / PENDING
    pending.mkdir(mode=0o700, exist_ok=True)
    if pending.is_symlink() or pending.is_mount():
        raise OSError(f"Choose a local folder for pending prefixes.\n{pending}")
    stem = slugify(name, fallback="NewGame")
    for _ in range(10):
        path = pending / f"{stem}@tmp-{secrets.token_hex(8)}"
        try:
            path.mkdir(mode=0o700)
            return path
        except FileExistsError:
            continue
    raise FileExistsError(f"Couldn't reserve a unique prefix in {pending}")


def _identity(path: Path):
    # Directory ctime changes on rename, so use the filesystem and inode.
    identity = directory_identity(path)
    return (str(identity[0]), str(identity[1])) if identity else None


def pending_identity(path: Path):
    if (path.parent.name != PENDING or not PENDING_NAME.fullmatch(path.name)
            or path.parent.is_symlink() or path.parent.is_mount() or path.is_mount()):
        raise OSError(f"Unexpected installer folder: {path}")
    identity = _identity(path)
    if not identity:
        raise OSError(f"Installer folder unavailable: {path}")
    return identity


def verify_pending(path, expected):
    if pending_identity(path) != expected:
        raise OSError(f"The installer folder was replaced: {path}")


def _move(source: Path, target: Path):
    # POSIX rename can silently replace an empty directory. Linux's
    # RENAME_NOREPLACE also covers a target created during the check.
    import ctypes
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("Non-replacing rename is unavailable")
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(target))


def _update_paths(con, gid, source, target):
    # Claim the recovery record under a write lock before reading the pin.
    # A second instance may already have processed it during startup.
    claimed = con.execute("DELETE FROM prefix_moves WHERE game_id=? AND source=? AND target=?",
                          (gid, str(source), str(target)))
    if claimed.rowcount != 1:
        raise sqlite3.IntegrityError("Prefix move no longer pending")
    row = con.execute("SELECT exe_path, install_dir FROM games WHERE id=? AND prefix_path=?",
                      (gid, str(source))).fetchone()
    if not row:
        raise sqlite3.IntegrityError("Prefix selection changed")
    exe, install = (remap_prefix_path(path, source, target) or path for path in row)
    con.execute("UPDATE games SET prefix_path=?, exe_path=?, install_dir=? WHERE id=?",
                (str(target), exe, install, gid))
    return exe, install


def recover_prefix_moves(con):
    """Inside init_db's transaction. Repair paths only, never replay a rename."""
    rows = con.execute("SELECT game_id, source, target, device, inode FROM prefix_moves").fetchall()
    for gid, old, new, dev, ino in rows:
        source, target = Path(old), Path(new)
        row = con.execute("SELECT prefix_path FROM games WHERE id=?", (gid,)).fetchone()
        try:
            if row != (old,) or _identity(source) == (dev, ino):
                # Superseded, or the move never happened. The original pin is valid.
                con.execute("DELETE FROM prefix_moves WHERE game_id=?", (gid,))
            elif _identity(target) == (dev, ino):
                _update_paths(con, gid, source, target)
                _NAGOLog.session(f"[prefix] recovered interrupted move for {gid}: {target}")
            else:
                _NAGOLog.session(f"[warn] cannot verify interrupted prefix move: {old} -> {new}")
        except OSError as exc:
            _NAGOLog.session(f"[warn] prefix recovery deferred for {gid}: {exc}")


def insert_entry(con, data, override):
    """Commit a usable entry before attempting to move an installer prefix.

    Return (game ID, installed prefix or empty string, warning). Ordinary
    adds pin their final path in the same transaction as the insert.
    """
    temp = data.get("tmp_prefix_path") if not override else None
    with con:
        if pick := data.get("_utility_pick"):
            from .launcher_import import verify_import
            if override != pick["utility_prefix"] or data["exe_path"] != pick["exe_path"]:
                raise OSError("The selected game or launcher changed. Reopen Add Game.")
            if not con.in_transaction:
                con.execute("BEGIN IMMEDIATE")
            verify_import(pick, con)
        gid = db_insert_game(con, data, override)
        if override or data["game_type"] not in ("proton", "gog"):
            return gid, "", ""
        if not temp:
            target = fresh_prefix(con, data["name"], gid)
            con.execute("UPDATE games SET prefix_path=? WHERE id=?", (str(target), gid))
            return gid, "", ""
        target = derive_prefix_path(data["name"], gid)
        source = Path(temp)
        identity = data.get("tmp_prefix_identity")
        verify_pending(source, identity)
        con.execute("UPDATE games SET prefix_path=? WHERE id=?", (str(source), gid))
        con.execute("INSERT INTO prefix_moves VALUES (?,?,?,?,?)",
                    (gid, str(source), str(target), *identity))

    moved = False
    try:
        busy = prefix_in_use_reason(source)
        if busy:
            raise OSError(busy)
        with con:
            # Stage all SQL before touching disk. Only the commit can fail
            # after rename, and the previous transaction holds the recovery record.
            exe, install = _update_paths(con, gid, source, target)
            verify_pending(source, identity)
            claims = prefix_claims(con, gid)
            if not available(source, claims) or not available(target, claims):
                raise OSError("Another entry references this installer folder or its destination.")
            _move(source, target)
            moved = True
    except (OSError, sqlite3.Error) as exc:
        if moved:
            pin = con.execute("SELECT prefix_path FROM games WHERE id=?", (gid,)).fetchone()
            if pin != (str(source),):
                raise
            if _identity(target) != identity:
                raise OSError(f"Cannot verify the moved prefix at {target}") from exc
            _move(target, source)
        # A concurrent recovery or folder replacement invalidates the fallback.
        # Keep the journal until we can verify which folder belongs to the entry.
        verify_pending(source, identity)
        with con:
            con.execute("DELETE FROM prefix_moves WHERE game_id=?", (gid,))
        _NAGOLog.session(f"[warn] kept installer prefix at {source}: {exc}")
        return gid, str(source), f"The entry uses its original installer folder:\n{source}\n\n{exc}"

    data.update(exe_path=exe, install_dir=install)
    _NAGOLog.session(f"[prefix] finalized {source} -> {target}")
    return gid, str(target), ""
