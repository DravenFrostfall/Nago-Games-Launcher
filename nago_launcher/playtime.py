"""Persistent play records. No prefix, save data or launch settings live here."""
from pathlib import Path


def init_archive(con):
    # The old playtime_archive is retired at startup. Keep these snapshots
    # separate, with no cascading FK or dependency on a surviving History row.
    con.execute("""
        CREATE TABLE IF NOT EXISTS play_records (
            id INTEGER PRIMARY KEY, name TEXT, game_type TEXT, exe_path TEXT,
            gog_id TEXT, launcher_key TEXT, playtime_minutes INTEGER,
            last_session_minutes INTEGER, last_played TEXT,
            archived_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # SQLite writes the last committed counters in the deletion transaction.
    # An archive failure must abort removal, even for an old History entry.
    game = "COALESCE(OLD.is_tool,0)=0"
    for name, event, condition in (
        ("games", "DELETE ON games", game),
        ("history", "DELETE ON history", "1"),
        ("conversion", "UPDATE OF is_tool ON games", game + " AND NEW.is_tool=1"),
    ):
        con.execute(f"""
            CREATE TRIGGER IF NOT EXISTS preserve_{name}_playtime
            BEFORE {event}
            WHEN {condition} AND (OLD.playtime_minutes>0 OR OLD.last_session_minutes>0
                                  OR COALESCE(OLD.last_played,'')!='')
            BEGIN
                INSERT INTO play_records(name,game_type,exe_path,gog_id,launcher_key,
                                         playtime_minutes,last_session_minutes,last_played)
                VALUES(OLD.name,OLD.game_type,OLD.exe_path,OLD.gog_id,OLD.launcher_key,
                       OLD.playtime_minutes,OLD.last_session_minutes,OLD.last_played);
            END
        """)


def product(game):
    if game.get("game_type") == "steam":
        appid = game.get("exe_path") or game.get("store_key")
        return f"steam:{appid}" if appid else ""
    gid = game.get("gog_id") or game.get("store_key")
    if gid and str(gid).isdecimal():
        return f"gog:{gid}"
    return game.get("launcher_key") or ""


def _name(game):
    return " ".join((game.get("name") or "").casefold().split())


def _exe(game):
    if game.get("game_type") == "steam":
        return ""
    return Path(game.get("exe_path") or "").name.casefold()


def rank(game, prior):
    """3 = same store product, 2 = same title and binary, 1 = ask first."""
    a, b = product(game), product(prior)
    if a and a == b:
        return 3
    name = _name(game)
    same_name = name and name == _name(prior)
    exe = _exe(game)
    same_exe = exe and exe == _exe(prior)
    if exe in {"start.sh", "game.exe", "launcher.exe", "start.exe"}:
        same_exe = same_exe and game.get("exe_path") == prior.get("exe_path")
    if (same_name and same_exe and not a and not b
            and game.get("exe_path") == prior.get("exe_path")
            and game.get("game_type") == prior.get("game_type")):
        return 2
    if a and b and a.split(":")[0] == b.split(":")[0]:
        return 0
    return int(bool(same_name or same_exe))


def candidates(game, rows):
    scored = [(rank(game, row), row) for row in rows]
    best = max((score for score, _ in scored), default=0)
    return best, [row for score, row in scored if score and score == best]


def restore_minutes(con, gid, prior):
    """Store totals can overlap local time. Never add cumulative counters."""
    con.execute("""
        UPDATE games SET playtime_minutes=MAX(COALESCE(playtime_minutes,0),?),
            last_session_minutes=CASE WHEN COALESCE(last_played,'')<=? THEN ?
                                      ELSE last_session_minutes END,
            last_played=MAX(COALESCE(last_played,''),?)
        WHERE id=? AND COALESCE(is_tool,0)=0
    """, (int(prior.get("playtime_minutes") or 0), prior.get("last_played") or "",
          int(prior.get("last_session_minutes") or 0), prior.get("last_played") or "", gid))


def restore_record(con, gid, game, confirm=None):
    if game.get("is_tool"):
        return False
    # Include History from before this migration. A cross-store reimport can
    # borrow its counters without consuming its save links or launch settings.
    fields = ("name,game_type,exe_path,gog_id,launcher_key,playtime_minutes,"
              "last_session_minutes,last_played")
    cur = con.execute(f"""SELECT {fields} FROM play_records
                          UNION ALL SELECT {fields} FROM history
                          WHERE playtime_minutes>0 OR last_session_minutes>0
                             OR COALESCE(last_played,'')!=''""")
    columns = [c[0] for c in cur.description]
    score, rows = candidates(game, (dict(zip(columns, r)) for r in cur))
    # Repeated re-installs yield snapshots of the same counters. Keep all
    # records on disk but offer the highest total per identity only once.
    grouped = {}
    for row in rows:
        key = product(row) or (_name(row), row["exe_path"], row["game_type"])
        prev = grouped.setdefault(key, row)
        prev["playtime_minutes"] = max(prev["playtime_minutes"] or 0, row["playtime_minutes"] or 0)
        if (row["last_played"] or "") > (prev["last_played"] or ""):
            prev.update(last_played=row["last_played"], last_session_minutes=row["last_session_minutes"])
    for row in grouped.values():
        if score < 2 or len(grouped) > 1:
            if not confirm or not confirm(row, False):
                continue
        restore_minutes(con, gid, row)
        con.commit()
        return True
    return False
