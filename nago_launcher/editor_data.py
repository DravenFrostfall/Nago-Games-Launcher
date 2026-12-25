"""SQLite operations for the game editor. No widgets or open connections escape here."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
import sqlite3

from .db import db_con


def _one(query, value):
    with closing(db_con()) as con:
        return con.execute(query, (value,)).fetchone()


def has_executable(path: str) -> bool:
    return _one("SELECT 1 FROM games WHERE exe_path=? LIMIT 1", path) is not None


def import_index():
    """Steam imports use app IDs. Other imports match an executable or install folder."""
    appids, exes, folders = set(), set(), set()
    with closing(db_con()) as con:
        for kind, exe, folder in con.execute("SELECT game_type, exe_path, install_dir FROM games"):
            if kind == "steam":
                appids.add(str(exe or ""))
            else:
                if exe:
                    exes.add(str(exe))
                if folder:
                    folders.add(str(folder).rstrip("/"))
    return appids, exes, folders


def prefix_candidates():
    with closing(db_con()) as con:
        return con.execute(
            "SELECT id, name, exe_path, game_type, is_tool, prefix_owned, prefix_path FROM games "
            "WHERE game_type IN ('proton','gog','steam')"
        ).fetchall()


def owner_proton(gid: int) -> str:
    row = _one("SELECT proton_path FROM games WHERE id=?", gid)
    return (row[0] or "").strip() if row else ""


def rating(gid: int) -> float:
    row = _one("SELECT rating FROM games WHERE id=?", gid)
    return float(row[0] or 0) if row else 0.0


def playtime(gid: int):
    row = _one("SELECT playtime_minutes, last_session_minutes, last_played FROM games WHERE id=?", gid)
    return (int(row[0] or 0), int(row[1] or 0), row[2] or "") if row else (0, 0, "")


def backup_summary(gid: int):
    return _one("SELECT ludusavi_title, last_backup, backup_location, backup_summary, "
                "last_auto_backup, auto_backup_summary FROM games WHERE id=?", gid)


def backup_list_key(gid: int):
    return _one("SELECT ludusavi_title, custom_save_paths, last_played, last_backup, "
                "last_auto_backup FROM games WHERE id=?", gid)


def backup_match(gid: int):
    return _one("SELECT ludusavi_title, ludusavi_confirmed FROM games WHERE id=?", gid)


def backup_suggestions(gid: int):
    return _one("SELECT ludusavi_suggestions FROM games WHERE id=?", gid)


def custom_paths(gid: int):
    return _one("SELECT custom_save_paths FROM games WHERE id=?", gid)


def _update(con, gid, fields):
    # Only the fixed column names below enter the SQL. None means leave the field
    # untouched. Empty strings and zero are intentional edits.
    values = {key: value for key, value in fields.items() if value is not None}
    if not values:
        return
    assignments = ", ".join(f"{key}=?" for key in values)
    changed = con.execute(f"UPDATE games SET {assignments} WHERE id=?", (*values.values(), gid))
    if changed.rowcount != 1:
        raise sqlite3.DatabaseError("Game no longer exists")


def update_backup(gid: int, *, title=None, last_backup=None, backup_location=None,
                  backup_summary=None, last_auto_backup=None, auto_backup_summary=None,
                  use_ludusavi=None, confirmed=None, suggestions=None, custom_save_paths=None):
    with closing(db_con()) as con, con:
        _update(con, gid, {
            "ludusavi_title": title, "last_backup": last_backup,
            "backup_location": backup_location, "backup_summary": backup_summary,
            "last_auto_backup": last_auto_backup, "auto_backup_summary": auto_backup_summary,
            "use_ludusavi": use_ludusavi, "ludusavi_confirmed": confirmed,
            "ludusavi_suggestions": suggestions, "custom_save_paths": custom_save_paths,
        })


@dataclass
class ArtworkChange:
    icon_path: str | None = None
    cover_path: str | None = None
    hero_path: str | None = None
    icon_src: str | None = None
    cover_src: str | None = None
    hero_src: str | None = None
    banner_zoom: float | None = None
    banner_pos: float | None = None
    banner_pos_x: float | None = None


@contextmanager
def artwork_change(gid: int):
    """Open the database before moving files. Save hero and framing together."""
    with closing(db_con()) as con, con:
        change = ArtworkChange()
        yield change
        _update(con, gid, {f.name: getattr(change, f.name) for f in fields(change)})


def set_art_source(gid: int, kind: str, url: str) -> None:
    if kind not in ("cover", "hero", "icon") or not gid:
        return
    with closing(db_con()) as con, con:
        _update(con, gid, {f"{kind}_src": url or ""})
