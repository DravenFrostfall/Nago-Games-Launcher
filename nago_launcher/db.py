"""SQLite database setup and access, Steam playtime, categories, and stored icons."""

from contextlib import closing
import io
import re
import sqlite3
from pathlib import Path

from .common import (
    _pil_image, _requests, ART_PATH, DB_PATH, HISTORY_ICONS, HISTORY_ICONS_OLD,
    OPTISCALER_GAMES, OPTISCALER_GAMES_OLD, PREFIXES_PATH, TOOLS_HOME, XDG_DATA,
)
from .config import merge_save_config, read_config
from .logs import _NAGOLog


def init_db():
    from .removal import _finish_pending_wipes, _migrate_umu_to_tools  # late import: removal imports this module
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    ART_PATH.mkdir(parents=True, exist_ok=True)
    PREFIXES_PATH.mkdir(parents=True, exist_ok=True)
    TOOLS_HOME.mkdir(parents=True, exist_ok=True)
    _migrate_umu_to_tools()
    # isolation_level=None disables Python's legacy implicit-transaction
    # management; the explicit BEGIN below puts EVERY statement — including
    # DDL — into one transaction. Without this, each CREATE/ALTER autocommits
    # individually (one fsync per statement: ~140ms on first run / migration,
    # and a kill mid-migration left partial DDL applied). One transaction =
    # one fsync, and migrations are atomic (all-or-nothing; the per-column
    # existence checks self-heal on retry either way).
    con = sqlite3.connect(DB_PATH, isolation_level=None)
    # MUST be set before BEGIN — PRAGMA foreign_keys is a silent no-op when
    # issued inside an open transaction, so setting it after the BEGIN below
    # would leave cascades inert for this whole connection.
    con.execute("PRAGMA foreign_keys=ON")
    # Keep the committed image readable until we know whether this startup
    # actually migrates anything. A cache spill could acquire an exclusive lock.
    con.execute("PRAGMA cache_spill=OFF")
    con.execute("BEGIN")
    old_schema = con.execute("PRAGMA schema_version").fetchone()[0]
    con.execute("""
        CREATE TABLE IF NOT EXISTS games (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL,
            exe_path TEXT NOT NULL,
            game_type TEXT DEFAULT 'native',
            proton_path TEXT,
            cover_path  TEXT,
            grid_id     INTEGER,
            last_played TEXT,
            playtime    INTEGER DEFAULT 0,
            notes       TEXT DEFAULT '',
            umu_enabled INTEGER DEFAULT 0,
            umu_gameid  TEXT DEFAULT '',
            umu_store   TEXT DEFAULT 'none',
            launch_args     TEXT DEFAULT '',
            env_vars        TEXT DEFAULT '',
            pre_launch_cmd  TEXT DEFAULT '',
            post_exit_cmd   TEXT DEFAULT '',
            auto_backup     INTEGER DEFAULT 0,
            use_ludusavi    INTEGER DEFAULT 1,
            gamescope_enabled INTEGER DEFAULT 0,
            upscale_enabled INTEGER DEFAULT 0,
            upscale_model   TEXT DEFAULT 'fast',
            upscale_crop    TEXT DEFAULT '',
            hdr_enabled     INTEGER DEFAULT 0,
            hdr_monitor     TEXT DEFAULT '',
            fsr4_upgrade    TEXT DEFAULT '',
            optiscaler_dll  TEXT DEFAULT '',
            reshade         TEXT DEFAULT '',
            fsr4_indicator  INTEGER DEFAULT 0,
            install_dir     TEXT DEFAULT '',
            custom_save_paths TEXT DEFAULT '',
            mangohud_enabled INTEGER DEFAULT 0,
            fps_limit       INTEGER DEFAULT 0,
            proton_fps      INTEGER DEFAULT 0,
            dxvk_hud_auto   INTEGER,
            fps_limiter     INTEGER DEFAULT 1,
            fps_overlay     INTEGER DEFAULT 0,
            rating REAL DEFAULT 0,
            store_url TEXT DEFAULT '',
            is_tool INTEGER DEFAULT 0,
            use_comet INTEGER DEFAULT 0,
            prefix_owned INTEGER DEFAULT 1,
            tool_dpi INTEGER DEFAULT 0
        )
    """)
    # Migrate existing DBs that pre-date the umu_* columns
    cur = con.execute("PRAGMA table_info(games)")
    existing_cols = {row[1] for row in cur.fetchall()}
    for col, ddl in [
        ("umu_enabled",    "INTEGER DEFAULT 0"),
        ("umu_gameid",     "TEXT DEFAULT ''"),
        ("umu_store",      "TEXT DEFAULT 'none'"),
        ("sort_pos",       "INTEGER DEFAULT 0"),
        ("launch_args",    "TEXT DEFAULT ''"),
        ("env_vars",       "TEXT DEFAULT ''"),
        ("pre_launch_cmd",   "TEXT DEFAULT ''"),
        ("post_exit_cmd",    "TEXT DEFAULT ''"),
        ("auto_backup",      "INTEGER DEFAULT 0"),
        ("gamescope_enabled", "INTEGER DEFAULT 0"),
        ("playtime_minutes", "INTEGER DEFAULT 0"),
        ("added_at",         "TEXT DEFAULT ''"),
        ("vn_jp_locale",     "INTEGER DEFAULT 0"),
        ("use_wined3d",      "INTEGER DEFAULT 0"),
        ("use_wow64",        "INTEGER DEFAULT 0"),
        ("use_wayland",      "INTEGER DEFAULT 0"),
        ("no_esync",         "INTEGER DEFAULT 0"),
        ("no_fsync",         "INTEGER DEFAULT 0"),
        ("no_ntsync",        "INTEGER DEFAULT 0"),
        ("legacy_mediaconv", "INTEGER DEFAULT 0"),
        ("video_decode_mode","TEXT DEFAULT 'default'"),
        ("legacy_dx",        "INTEGER DEFAULT 0"),
        ("sdl_input",        "INTEGER DEFAULT 0"),
        # Graphics API hint: every API the running game was seen rendering
        # with, the last session's, and the detection rules they came from.
        ("dx_seen",          "TEXT DEFAULT ''"),
        ("dx_key",           "TEXT DEFAULT ''"),
        ("dx_last",          "TEXT DEFAULT ''"),
        ("last_played", "TEXT"),
        ("last_session_minutes", "INTEGER DEFAULT 0"),
        ("upscale_enabled",  "INTEGER DEFAULT 0"),
        ("upscale_model",    "TEXT DEFAULT 'fast'"),
        ("upscale_crop",     "TEXT DEFAULT ''"),
        ("hdr_enabled",      "INTEGER DEFAULT 0"),
        ("hdr_monitor",      "TEXT DEFAULT ''"),
        ("hidden",           "INTEGER DEFAULT 0"),
        ("fsr4_upgrade",     "TEXT DEFAULT ''"),
        ("optiscaler_dll",   "TEXT DEFAULT ''"),
        ("reshade",          "TEXT DEFAULT ''"),
        ("fsr4_indicator",   "INTEGER DEFAULT 0"),
        ("install_dir",      "TEXT DEFAULT ''"),
        ("custom_save_paths", "TEXT DEFAULT ''"),
        ("use_ludusavi",     "INTEGER DEFAULT 1"),
        ("mangohud_enabled", "INTEGER DEFAULT 0"),
        ("fps_limit",        "INTEGER DEFAULT 0"),
        ("proton_fps",       "INTEGER DEFAULT 0"),
        ("dxvk_hud_auto",    "INTEGER"),
        # No DEFAULT on purpose: rows from before the limiter/overlay split
        # stay NULL so _migrate_fps_split below can convert their old columns.
        ("fps_limiter",      "INTEGER"),
        ("fps_overlay",      "INTEGER"),
        ("rating",           "REAL DEFAULT 0"),
        ("store_url",        "TEXT DEFAULT ''"),
        ("companion_path",   "TEXT DEFAULT ''"),
        ("companion_name",   "TEXT DEFAULT ''"),
        ("is_tool",          "INTEGER DEFAULT 0"),
        ("use_comet",        "INTEGER DEFAULT 0"),
        # steam_opts: JSON blob of the Steam Launch Options generator's control
        # states (Advanced tab, Steam entries only). Deliberately NOT stored in
        # the real no_esync / use_wow64 / gamescope_enabled columns: those drive
        # NAGO's own launch path, and a Steam row carrying them set would be a
        # live behaviour change the day anything makes them apply to Steam.
        # Steam's wrapper reads the saved settings by App ID and a stable
        # original row ID. Keep that ID outside the editable settings.
        ("steam_opti_id", "INTEGER DEFAULT 0"),
        ("steam_opts",       "TEXT DEFAULT ''"),
        # use_nwjs: run this Proton entry through the NW.js runtime instead.
        # An OVERRIDE on the launch path, not a runner: exe_path stays the
        # game's own .exe and game_type stays "proton", so the duplicate check,
        # install-dir walk, ludusavi library root, badge logic and the
        # WINDOWS_EXE_EXTS rule all keep working unchanged, and the prefix that
        # gets created is the fallback rather than dead weight.
        #
        # A column rather than a derived value, unlike everything else added
        # this session: an RPG Maker game the user deliberately runs under
        # Proton is indistinguishable on disk from one they chose to run
        # natively. Deriving would be guessing, and this drives launch
        # behaviour rather than a label — a label that abstains is harmless,
        # a launch path that guesses is not.
        ("use_nwjs",         "INTEGER DEFAULT 0"),
        # Edit dialog banner. hero_path: SteamGridDB hero (wide art) stored
        # under ART_PATH/heroes; empty falls back to the cover. banner_zoom /
        # banner_pos: how the banner image is framed (1.0 = fit the width,
        # pos 0-100 = vertical focus, 50 = centred; banner_pos_x the same
        # horizontally — it matters once zoomed in, or for very wide art).
        # Display only.
        ("hero_path",        "TEXT DEFAULT ''"),
        ("banner_zoom",      "REAL DEFAULT 1"),
        ("banner_pos",       "REAL DEFAULT 50"),
        ("banner_pos_x",     "REAL DEFAULT 50"),
        # upscaler_scan: last "Game supports" result plus a fingerprint of
        # the files it came from (_upscaler_scan_cached). Display only.
        ("upscaler_scan",    "TEXT DEFAULT ''"),
        # icon_path: small square icon (ART_PATH/icons) shown in History.
        ("icon_path",        "TEXT DEFAULT ''"),
        # Where each picture was picked from (SteamGridDB/VNDB URL; '' for a
        # local file or unknown). The art window marks that tile "Current"
        # and treats clicking it as no change — no second download.
        ("cover_src",        "TEXT DEFAULT ''"),
        ("hero_src",         "TEXT DEFAULT ''"),
        ("icon_src",         "TEXT DEFAULT ''"),
    ]:
        if col not in existing_cols:
            con.execute(f"ALTER TABLE games ADD COLUMN {col} {ddl}")
    con.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL UNIQUE,
            sort_pos INTEGER DEFAULT 0
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS game_categories (
            game_id     INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            sort_pos    INTEGER DEFAULT 0,
            PRIMARY KEY (game_id, category_id),
            FOREIGN KEY (game_id)     REFERENCES games(id)      ON DELETE CASCADE,
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS playtime_archive (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            exe_filename         TEXT NOT NULL,
            game_type            TEXT NOT NULL,
            store_key            TEXT DEFAULT '',
            game_name            TEXT NOT NULL,
            playtime_minutes     INTEGER DEFAULT 0,
            last_session_minutes INTEGER DEFAULT 0,
            last_played          TEXT DEFAULT '',
            archived_at          TEXT NOT NULL,
            prefix_path          TEXT DEFAULT '',
            -- per-game config fields
            launch_args          TEXT DEFAULT '',
            env_vars             TEXT DEFAULT '',
            pre_launch_cmd       TEXT DEFAULT '',
            post_exit_cmd        TEXT DEFAULT '',
            auto_backup          INTEGER DEFAULT 0,
            use_ludusavi         INTEGER DEFAULT 1,
            ludusavi_title       TEXT DEFAULT '',
            gamescope_enabled    INTEGER DEFAULT 0,
            upscale_enabled      INTEGER DEFAULT 0,
            upscale_model        TEXT DEFAULT 'fast',
            upscale_crop         TEXT DEFAULT '',
            hdr_enabled          INTEGER DEFAULT 0,
            fsr4_upgrade         TEXT DEFAULT '',
            optiscaler_dll       TEXT DEFAULT '',
            reshade              TEXT DEFAULT '',
            use_wined3d          INTEGER DEFAULT 0,
            use_wow64            INTEGER DEFAULT 0,
            use_wayland          INTEGER DEFAULT 0,
            no_esync             INTEGER DEFAULT 0,
            no_fsync             INTEGER DEFAULT 0,
            no_ntsync            INTEGER DEFAULT 0,
            legacy_mediaconv     INTEGER DEFAULT 0,
            video_decode_mode    TEXT DEFAULT 'default',
            vn_jp_locale         INTEGER DEFAULT 0,
            legacy_dx            INTEGER DEFAULT 0,
            sdl_input            INTEGER DEFAULT 0,
            added_at             TEXT DEFAULT '',
            category_names       TEXT DEFAULT '',
            mangohud_enabled     INTEGER DEFAULT 0,
            fps_limit            INTEGER DEFAULT 0,
            rating               REAL    DEFAULT 0
        )
    """)
    # Migrate playtime_archive to add prefix_path if missing
    cur = con.execute("PRAGMA table_info(playtime_archive)")
    pa_cols = {row[1] for row in cur.fetchall()}
    if "prefix_path" not in pa_cols:
        con.execute("ALTER TABLE playtime_archive ADD COLUMN prefix_path TEXT DEFAULT ''")
    if "last_session_minutes" not in pa_cols:
        con.execute("ALTER TABLE playtime_archive ADD COLUMN last_session_minutes INTEGER DEFAULT 0")
    # Config archive columns — added as a batch; each guarded individually for safety
    for _pac, _padef in [
        ("launch_args",       "TEXT DEFAULT ''"),
        ("env_vars",          "TEXT DEFAULT ''"),
        ("pre_launch_cmd",    "TEXT DEFAULT ''"),
        ("post_exit_cmd",     "TEXT DEFAULT ''"),
        ("auto_backup",       "INTEGER DEFAULT 0"),
        ("ludusavi_title",    "TEXT DEFAULT ''"),
        ("gamescope_enabled", "INTEGER DEFAULT 0"),
        ("upscale_enabled",   "INTEGER DEFAULT 0"),
        ("upscale_model",     "TEXT DEFAULT 'fast'"),
        ("upscale_crop",      "TEXT DEFAULT ''"),
        ("hdr_enabled",       "INTEGER DEFAULT 0"),
        ("fsr4_upgrade",      "TEXT DEFAULT ''"),
        ("optiscaler_dll",    "TEXT DEFAULT ''"),
        ("reshade",           "TEXT DEFAULT ''"),
        ("use_wined3d",       "INTEGER DEFAULT 0"),
        ("use_wow64",         "INTEGER DEFAULT 0"),
        ("use_wayland",       "INTEGER DEFAULT 0"),
        ("no_esync",          "INTEGER DEFAULT 0"),
        ("no_fsync",          "INTEGER DEFAULT 0"),
        ("no_ntsync",         "INTEGER DEFAULT 0"),
        ("legacy_mediaconv",  "INTEGER DEFAULT 0"),
        ("video_decode_mode", "TEXT DEFAULT 'default'"),
        ("vn_jp_locale",      "INTEGER DEFAULT 0"),
        ("legacy_dx",         "INTEGER DEFAULT 0"),
        ("sdl_input",         "INTEGER DEFAULT 0"),
        ("added_at",           "TEXT DEFAULT ''"),
        ("category_names",     "TEXT DEFAULT ''"),
        ("use_ludusavi",       "INTEGER DEFAULT 1"),
        ("mangohud_enabled",   "INTEGER DEFAULT 0"),
        ("fps_limit",          "INTEGER DEFAULT 0"),
        ("rating",             "REAL DEFAULT 0"),
    ]:
        if _pac not in pa_cols:
            con.execute(f"ALTER TABLE playtime_archive ADD COLUMN {_pac} {_padef}")
    # Migrate games to add prefix_path override if missing
    cur = con.execute("PRAGMA table_info(games)")
    existing_cols = {row[1] for row in cur.fetchall()}
    if "prefix_path" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN prefix_path TEXT DEFAULT ''")
    # Existing rows predate sharing. New borrowed prefixes use 0 and
    # require a separate owner check before explicit prefix deletion.
    if "prefix_owned" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN prefix_owned INTEGER DEFAULT 1")
    # tool_dpi: Wine LogPixels override applied only while THIS tool runs
    # (set before launch, restored on exit). 0 = off (never touch the
    # registry). Tools only — the launch bracket is gated on is_tool.
    if "tool_dpi" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN tool_dpi INTEGER DEFAULT 0")
    # Ludusavi save-backup: resolved manifest title override + last successful backup stamp
    if "ludusavi_title" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN ludusavi_title TEXT DEFAULT ''")
    # 1 once the user has OK'd ludusavi_title (the ✓ on the Save backups tab,
    # or a pick from the match picker). Auto-backup on exit waits for it.
    if "ludusavi_confirmed" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN ludusavi_confirmed INTEGER DEFAULT 0")
    # Folder key for this game's save backups (backup_engine.backup_root).
    # Empty = the game id; a game back from History keeps its old key.
    # The match's other guesses, [[title, save files], …], for the match
    # dropdown on the Save backups tab.
    if "ludusavi_suggestions" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN ludusavi_suggestions TEXT DEFAULT ''")
    if "backup_key" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN backup_key TEXT DEFAULT ''")
    if "last_backup" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN last_backup TEXT DEFAULT ''")
    # Absolute path to the ludusavi backup folder for this game (verified at
    # backup time). Lets the Save Backups card check the backup still exists
    # on disk instead of blindly trusting the last_backup timestamp.
    if "backup_location" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN backup_location TEXT DEFAULT ''")
    # GOG store ID (from goggame-<id>.info) — enables GOG-ID matching in ludusavi
    # find (more reliable than name) and lets the <storeGameId> placeholder resolve
    # for GOG games whose manifest save paths use it.
    if "launcher_key" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN launcher_key TEXT DEFAULT ''")
    if "gog_id" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN gog_id TEXT DEFAULT ''")
    if "backup_summary" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN backup_summary TEXT DEFAULT ''")
    if "last_auto_backup" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN last_auto_backup TEXT DEFAULT ''")
    if "auto_backup_summary" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN auto_backup_summary TEXT DEFAULT ''")
    if "renpy_save_dir" not in existing_cols:
        con.execute("ALTER TABLE games ADD COLUMN renpy_save_dir TEXT DEFAULT ''")

    # Steam stale-flag cleanup: NAGO doesn't own the Steam launch lifetime, so
    # gamescope_enabled/upscale_enabled/mangohud_enabled can never take effect
    # for Steam-type games (all three need NAGO to wrap the command). Older
    # builds let these flags leak in when a user switched a saved Proton/native
    # game to Steam. Clear them in-place at startup — cheap, idempotent, fixes
    # existing DBs without manual editing.
    #
    # hdr_enabled is deliberately NOT cleared any more. Steam HDR is display-
    # side (kscreen-doctor/gdctl before the steam:// handoff, restored on exit
    # — see _hdr_will_fire), so the flag is live for Steam entries. Leaving it
    # in this list silently undid the user's HDR tick on every NAGO restart.
    con.execute("""
        UPDATE games
        SET gamescope_enabled = 0,
            upscale_enabled = 0,
            mangohud_enabled = 0
        WHERE game_type = 'steam'
          AND (gamescope_enabled = 1 OR upscale_enabled = 1 OR mangohud_enabled = 1)
    """)
    _migrate_fps_split(con)
    _migrate_esync(con)

    # Migrate game_categories to add sort_pos if missing
    cur = con.execute("PRAGMA table_info(game_categories)")
    gc_cols = {row[1] for row in cur.fetchall()}
    if "sort_pos" not in gc_cols:
        con.execute("ALTER TABLE game_categories ADD COLUMN sort_pos INTEGER DEFAULT 0")

    # One-time cleanup of orphan memberships. foreign_keys defaulted to OFF on
    # every connection until now, so the declared ON DELETE CASCADE never ran:
    # every game or category deleted over the life of this DB left its
    # game_categories rows behind. Those rows are invisible in the UI but skew
    # MAX(sort_pos) on insert and would hard-fail a future FK integrity check.
    # Deleting child rows can't itself violate a constraint, so this is safe to
    # run unconditionally inside the migration transaction.
    _orphans = con.execute("""
        DELETE FROM game_categories
        WHERE game_id     NOT IN (SELECT id FROM games)
           OR category_id NOT IN (SELECT id FROM categories)
    """).rowcount
    if _orphans > 0:
        _NAGOLog.session(f"init_db: removed {_orphans} orphan game_categories row(s) "
                         f"left by pre-PRAGMA cascade failures")
    # History: the shells of games moved out of the Library (history_add).
    con.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            name                 TEXT NOT NULL,
            game_type            TEXT DEFAULT '',
            exe_path             TEXT DEFAULT '',
            install_dir          TEXT DEFAULT '',
            store_key            TEXT DEFAULT '',
            umu_store            TEXT DEFAULT '',
            gog_id               TEXT DEFAULT '',
            store_url            TEXT DEFAULT '',
            launch_args          TEXT DEFAULT '',
            env_vars             TEXT DEFAULT '',
            playtime_minutes     INTEGER DEFAULT 0,
            last_session_minutes INTEGER DEFAULT 0,
            last_played          TEXT DEFAULT '',
            moved_at             TEXT NOT NULL,
            backups              TEXT DEFAULT '',
            icon_path            TEXT DEFAULT '',
            rating               REAL DEFAULT 0,
            categories           TEXT DEFAULT ''
        )
    """)
    _hcols = {r[1] for r in con.execute("PRAGMA table_info(history)")}
    for _c, _d in (("steam_opts", "TEXT DEFAULT ''"), ("steam_opti_id", "INTEGER DEFAULT 0"),
                   ("companion_name", "TEXT DEFAULT ''"), ("companion_path", "TEXT DEFAULT ''"),
                   ("launcher_key", "TEXT DEFAULT ''"), ("auto_backup", "INTEGER DEFAULT 0"),
                   ("icon_path", "TEXT DEFAULT ''"), ("rating", "REAL DEFAULT 0"),
                   ("categories", "TEXT DEFAULT ''"), ("backup_key", "TEXT DEFAULT ''"),
                   ("ludusavi_title", "TEXT DEFAULT ''"),
                   ("ludusavi_confirmed", "INTEGER DEFAULT 0"),
                   ("use_ludusavi", "INTEGER DEFAULT 1"),
                   ("custom_save_paths", "TEXT DEFAULT ''"),
                   ("prefix_path", "TEXT DEFAULT ''"),
                   ("prefix_owned", "INTEGER DEFAULT 0")):
        if _c not in _hcols:
            con.execute(f"ALTER TABLE history ADD COLUMN {_c} {_d}")
    # Seed once from pre-dropdown shortcuts, including games already in History.
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companions'").fetchone():
        con.execute("CREATE TABLE companions(path TEXT PRIMARY KEY, name TEXT NOT NULL)")
        for path, name in con.execute(
                "SELECT companion_path, companion_name FROM games WHERE companion_path != '' "
                "UNION ALL SELECT companion_path, companion_name FROM history WHERE companion_path != ''"):
            _remember_companion(con, path, name)
    from .playtime import init_archive
    init_archive(con)
    # Preserve pre-History data without reactivating automatic archive matching.
    # Both the snapshot and retirement are part of the migration transaction.
    if con.execute("SELECT 1 FROM playtime_archive LIMIT 1").fetchone():
        con.execute("CREATE TABLE IF NOT EXISTS legacy_playtime_archive AS "
                    "SELECT * FROM playtime_archive WHERE 0")
        con.execute("INSERT INTO legacy_playtime_archive SELECT * FROM playtime_archive")
        con.execute("DELETE FROM playtime_archive")
    # NAGO or Proton's OptiScaler used to be one choice for every game
    # (Settings → Tools); now each game has its own ('+proton' in
    # optiscaler_dll). Games that ran Proton's keep it. Guarded per row, so a
    # crash before the config write below just redoes nothing on retry.
    _opti_to_proton = read_config("optiscaler_manager") == "proton"
    if _opti_to_proton:
        for _t in ("games", "playtime_archive"):
            con.execute(f"UPDATE {_t} SET optiscaler_dll = optiscaler_dll || '+proton' "
                        "WHERE optiscaler_dll != '' AND optiscaler_dll NOT LIKE '%+proton%'")
    from .prefix_install import recover_prefix_moves
    con.execute("""CREATE TABLE IF NOT EXISTS prefix_moves (
        game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
        source TEXT NOT NULL, target TEXT NOT NULL,
        device TEXT NOT NULL, inode TEXT NOT NULL
    )""")
    if old_schema and (con.total_changes or _opti_to_proton or
                       con.execute("PRAGMA schema_version").fetchone()[0] != old_schema):
        from .recovery import snapshot
        try:
            snapshot("migration")
        except OSError:
            con.rollback()
            con.close()
            raise
    recover_prefix_moves(con)
    # Explicit COMMIT — con.commit() is a no-op under isolation_level=None
    # (the module isn't tracking the transaction; we opened it with BEGIN).
    con.execute("COMMIT")
    con.close()
    if _opti_to_proton:
        merge_save_config({"optiscaler_manager": "nago"})
    _finish_pending_wipes()

    # Clean up orphaned temp covers (slug_0.png) left by crashes during Add/Edit Game.
    # These are pending covers that were never committed because NAGO didn't exit cleanly.
    if ART_PATH.exists():
        referenced = set()
        try:
            c = sqlite3.connect(DB_PATH)
            for row in c.execute("SELECT cover_path FROM games WHERE cover_path != ''"):
                if row[0]:
                    referenced.add(row[0])
            c.close()
        except Exception as e:
            _NAGOLog.session(f"[warn] init_db: failed to query referenced covers: {e}")
            return  # Cannot identify orphans safely.
        for f in ART_PATH.glob("*_0.*"):
            if str(f) not in referenced:
                try:
                    f.unlink()
                except Exception as e:
                    _NAGOLog.session(f"[warn] init_db: failed to remove orphan cover {f.name}: {e}")

    _move_old_folders()

    # Playtime archive — survives game deletion, keyed by exe filename + game type
def _migrate_esync(con):
    """The esync switch is gone (Proton 11 removed esync). A game that had it
    off keeps that as PROTON_NO_ESYNC=1 in its Env field, where it can be seen
    and still works on Proton 10 and older. Resetting the column makes this
    run once per game."""
    con.execute("UPDATE games SET env_vars = TRIM(COALESCE(env_vars, '') || ' PROTON_NO_ESYNC=1') "
                "WHERE no_esync = 1 AND game_type IN ('proton', 'gog') "
                "AND COALESCE(env_vars, '') NOT LIKE '%PROTON_NO_ESYNC=%'")
    con.execute("UPDATE games SET no_esync = 0 WHERE no_esync = 1")


def _migrate_fps_split(con):
    """Convert rows saved with the old single Overlay control (Off / MangoHud
    / Proton) into Frame limiter + Overlay switch. Runs on every start but
    only touches rows whose fps_limiter is still NULL. See
    game_settings.legacy_fps_settings for the mapping."""
    import shutil
    from .config import get_setting
    from .game_settings import legacy_fps_settings
    from .prefix import parse_env_lines
    # One build had an Off segment (0) that kept the limit but didn't cap.
    # Off is gone: such a row becomes MangoHud with "No FPS cap", same effect.
    con.execute("UPDATE games SET fps_limiter = 1, fps_limit = 0 "
                "WHERE fps_limiter = 0 AND game_type != 'steam'")
    rows = con.execute(
        "SELECT id, game_type, proton_fps, mangohud_enabled, fps_limit, env_vars, "
        "dxvk_hud_auto FROM games WHERE fps_limiter IS NULL").fetchall()
    if not rows:
        return
    mangohud = bool(shutil.which("mangohud"))
    try:
        global_env = parse_env_lines(get_setting("global_env") or "")
    except Exception:
        global_env = {}
    for r in rows:
        game = dict(zip(("id", "game_type", "proton_fps", "mangohud_enabled",
                         "fps_limit", "env_vars", "dxvk_hud_auto"), r))
        limiter, overlay, env = legacy_fps_settings(
            game, mangohud_installed=mangohud, global_env=global_env)
        con.execute("UPDATE games SET fps_limiter=?, fps_overlay=?, env_vars=? WHERE id=?",
                    (int(limiter), int(overlay),
                     env if env != (game["env_vars"] or "").strip() else game["env_vars"],
                     game["id"]))
    _NAGOLog.session(f"Frame limiter: converted {len(rows)} entr"
                  f"{'y' if len(rows) == 1 else 'ies'} from the old Overlay setting")


def _move_old_folders():
    """One-time moves from older layouts. History's kept icons went to
    ~/…/nago-launcher/history_icons, now covers/history with the other art
    (their paths in the history table are rewritten to match). OptiScaler's
    per-game ini and logs went to nago-launcher/optiscaler, now
    tools/optiscaler/games, inside the tool's own folder. Never raises."""
    import shutil
    for old, new in ((HISTORY_ICONS_OLD, HISTORY_ICONS),
                     (OPTISCALER_GAMES_OLD, OPTISCALER_GAMES)):
        try:
            if not old.is_dir() or old.is_symlink():
                continue
            new.mkdir(parents=True, exist_ok=True)
            for item in list(old.iterdir()):
                dest = new / item.name
                if dest.exists():
                    continue                    # never overwrite; left in old
                shutil.move(str(item), str(dest))
            if old == HISTORY_ICONS_OLD:
                c = sqlite3.connect(DB_PATH)
                try:
                    c.execute("UPDATE history SET icon_path = ? || substr(icon_path, ?) "
                              "WHERE icon_path LIKE ?",
                              (str(new), len(str(old)) + 1, str(old) + "/%"))
                    c.commit()
                except sqlite3.OperationalError:
                    pass                        # no history table yet
                finally:
                    c.close()
            try:
                old.rmdir()                     # only if it ended up empty
            except OSError:
                pass
            _NAGOLog.session(f"[startup] moved {old} → {new}")
        except Exception as e:
            _NAGOLog.session(f"[warn] moving {old} → {new}: {e}")


def db_con():
    """Open and return a SQLite connection to the NAGO database.
    Caller is responsible for calling con.close() when done.

    foreign_keys is OFF by default in SQLite and is a PER-CONNECTION setting,
    so it must be re-enabled on every single connection — without it the
    ON DELETE CASCADE declared on game_categories is silently inert and
    deleting a game or a category leaves orphan membership rows behind.
    """
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys=ON")
    return con


def db_get_game(game_id: int, *, con=None) -> dict | None:
    """Read the whole row. A supplied connection belongs to the caller."""
    if con is None:
        with closing(db_con()) as connection:
            return db_get_game(game_id, con=connection)
    cur = con.execute("SELECT * FROM games WHERE id=?", (game_id,))
    row = cur.fetchone()
    return dict(zip((col[0] for col in cur.description), row)) if row else None


# Add and Edit share exactly these columns. Only these fixed identifiers go
# into SQL. Dialog-only data, artwork, prefix ownership and playtime have
# separate lifecycles and must never leak into an ordinary settings update.
_GAME_REQUIRED = (
    "name", "exe_path", "game_type", "proton_path", "umu_enabled", "umu_gameid",
    "umu_store", "launch_args", "env_vars", "pre_launch_cmd", "post_exit_cmd",
)
_GAME_DEFAULTS = {
    "vn_jp_locale": 0, "use_wined3d": 0, "use_wow64": 0, "use_wayland": 0,
    "no_esync": 0, "no_fsync": 0, "no_ntsync": 0, "legacy_mediaconv": 0,
    "video_decode_mode": "default", "legacy_dx": 0, "sdl_input": 0, "auto_backup": 0,
    "use_ludusavi": 1, "gamescope_enabled": 0, "upscale_enabled": 0,
    "upscale_model": "fast", "upscale_crop": "", "hdr_enabled": 0,
    "hdr_monitor": "", "gog_id": "", "launcher_key": "", "fsr4_upgrade": "", "optiscaler_dll": "",
    "reshade": "",
    "fsr4_indicator": 0, "mangohud_enabled": 0, "fps_limit": 0, "proton_fps": 0,
    "dxvk_hud_auto": None, "fps_limiter": 1, "fps_overlay": 0, "rating": 0,
    "companion_name": "", "companion_path": "",
    "store_url": "", "install_dir": "", "is_tool": 0, "tool_dpi": 0,
    "use_comet": 0, "steam_opts": "", "use_nwjs": 0,
}
_GAME_FIELDS = (*_GAME_REQUIRED, *_GAME_DEFAULTS)


def _game_values(data):
    return tuple(data[k] for k in _GAME_REQUIRED) + tuple(
        data.get(k, default) for k, default in _GAME_DEFAULTS.items())


def db_insert_game(con, data: dict, prefix_override: str) -> int:
    """Insert a dialog entry, including borrowed prefix ownership, without committing."""
    cur = con.execute(
        f"INSERT INTO games ({', '.join(_GAME_FIELDS)}, prefix_path, prefix_owned, sort_pos, added_at) "
        f"VALUES ({', '.join('?' for _ in _GAME_FIELDS)}, ?, ?, "
        "(SELECT COALESCE(MAX(sort_pos), 0) + 1 FROM games), datetime('now'))",
        (*_game_values(data), prefix_override, int(not prefix_override)))
    return cur.lastrowid


def _remember_companion(con, path, name):
    from .companions import storage
    # Keep the first name as the default. Rename shortcuts per game only.
    if path and Path(path).is_relative_to(storage()):
        con.execute("INSERT OR IGNORE INTO companions(path, name) VALUES (?, ?)", (path, name or ""))


def db_update_game(con, game_id: int, data: dict):
    """Update shared settings in the caller's edit transaction."""
    assignments = ", ".join(f"{key}=?" for key in _GAME_FIELDS)
    cur = con.execute(f"UPDATE games SET {assignments} WHERE id=?",
                      (*_game_values(data), game_id))
    if cur.rowcount != 1:
        raise sqlite3.DatabaseError("Entry no longer exists")
    _remember_companion(con, data.get("companion_path"), data.get("companion_name"))


# ── Steam playtime helpers ─────────────────────────────────────────────────────
def steam_playtime_for_appid(appid: str, api_key: str) -> int:
    """
    Return playtime in minutes for the given Steam appid via the Steam Web API.
    Returns 0 if no key is provided, the game is not found, or any error occurs.
    """
    api_key = (api_key or "").strip()
    if not api_key:
        return 0
    userid = _get_local_steam_userid()
    if not userid:
        return 0
    try:
        url = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
        params = {
            "key":                       api_key,
            "steamid":                   userid,
            "include_played_free_games": 1,
            "appids_filter[0]":          appid,
            "format":                    "json",
        }
        resp = _requests().get(url, params=params, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        games = data.get("response", {}).get("games", [])
        for g in games:
            if str(g.get("appid", "")) == str(appid):
                return int(g.get("playtime_forever", 0))
        return 0
    except Exception as e:
        _NAGOLog.session(f"[warn] steam_playtime_for_appid({appid}): {e}")
        return 0


def _get_local_steam_userid() -> str:
    """
    Resolve the Steam64 ID of the locally-logged-in Steam user by reading
    loginusers.vdf. This file is written by all Steam clients (native, Flatpak,
    and snap) at install time and updated on every login — it's login metadata,
    not playtime, so it's still available offline.

    Returns the SteamID of the most recently used account, or empty string if
    Steam isn't installed locally. Note: Steam's Web API doesn't expose any way
    to resolve a user without already knowing their SteamID, so this disk-based
    lookup is the only practical option.
    """
    for candidate in (
        Path.home() / ".steam" / "steam" / "config" / "loginusers.vdf",
        XDG_DATA / "Steam" / "config" / "loginusers.vdf",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam" / "config" / "loginusers.vdf",
    ):
        if not candidate.exists():
            continue
        try:
            text = candidate.read_text(errors="replace")
        except OSError:
            continue
        # Line-by-line scan: each account is its numeric id on a line of its
        # own, then "Key" "value" lines. No need for a full VDF parser.
        accounts: dict[str, int] = {}     # id -> last login time
        current_id = ""
        for line in text.splitlines():
            if m := re.fullmatch(r'\s*"(\d{11,})"\s*', line):
                current_id = m[1]
                accounts[current_id] = 0
            elif current_id and (m := re.match(r'\s*"(\w+)"\s+"(\d+)"', line)):
                key = m[1].lower()
                if key == "mostrecent" and m[2] == "1":
                    return current_id
                if key == "timestamp":
                    accounts[current_id] = int(m[2])
        if accounts:
            # No account is marked active: the one that signed in last.
            return max(accounts, key=accounts.get)
    return ""

def steam_bulk_playtime_fetch(api_key: str) -> dict:
    """
    Fetch playtime for every game in the user's Steam library in one API call.
    Returns {str(appid): int(minutes_forever)}.
    Returns {} on any error or if no API key is provided.
    Only used at startup to avoid N individual API calls.
    """
    api_key = (api_key or "").strip()
    if not api_key:
        return {}
    userid = _get_local_steam_userid()
    if not userid:
        return {}
    try:
        url = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
        params = {
            "key":                       api_key,
            "steamid":                   userid,
            "include_played_free_games": 1,
            "format":                    "json",
        }
        resp = _requests().get(url, params=params, timeout=12)
        resp.raise_for_status()
        data = resp.json()
        games = data.get("response", {}).get("games", [])
        return {str(g["appid"]): int(g.get("playtime_forever", 0)) for g in games}
    except Exception as e:
        _NAGOLog.session(f"[warn] steam_bulk_playtime_fetch: {e}")
        return {}


def format_playtime(minutes: int) -> str:
    """Convert total minutes to '86h 23m', '45m', or '' for zero."""
    if not minutes or minutes <= 0:
        return ""
    h, m = divmod(int(minutes), 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m"


# ──────────────────────────────────────────────────────────────────────────────

def db_get_categories() -> list[dict]:
    con = db_con()
    try:
        cur = con.execute("SELECT id, name FROM categories ORDER BY sort_pos, name COLLATE NOCASE")
        return [{"id": r[0], "name": r[1]} for r in cur.fetchall()]
    finally:
        con.close()

def db_add_category(name: str) -> int:
    con = db_con()
    try:
        cur = con.execute("INSERT INTO categories (name, sort_pos) VALUES (?, (SELECT COALESCE(MAX(sort_pos),0)+1 FROM categories))", (name,))
        cid = cur.lastrowid
        con.commit()
        return cid
    finally:
        con.close()

def db_rename_category(cid: int, name: str):
    con = db_con()
    try:
        con.execute("UPDATE categories SET name=? WHERE id=?", (name, cid))
        con.commit()
    finally:
        con.close()

def db_delete_category(cid: int):
    con = db_con()
    try:
        con.execute("DELETE FROM categories WHERE id=?", (cid,))
        con.commit()
    finally:
        con.close()

def db_category_positions(con, category_id: int) -> dict[int, int]:
    return dict(con.execute(
        "SELECT game_id, sort_pos FROM game_categories WHERE category_id=?", (category_id,)
    ))


def db_get_game_categories(game_id: int) -> list[int]:
    con = db_con()
    try:
        cur = con.execute("SELECT category_id FROM game_categories WHERE game_id=?", (game_id,))
        return [r[0] for r in cur.fetchall()]
    finally:
        con.close()

def db_set_game_categories(game_id: int, category_ids: list[int]):
    """Replace this game's category memberships (wholesale — callers rely on that).

    sort_pos is the user's drag-to-reorder position WITHIN a category
    (written by the DnD handler). Memberships that already existed keep
    their sort_pos; only genuinely NEW memberships are appended at
    MAX(sort_pos)+1.

    Previously every save deleted and re-inserted all rows at MAX+1, so
    merely opening the category dialog and clicking OK silently sent the
    game to the bottom of every category it belonged to. That was
    invisible because _assign_categories never refreshed the grid.
    """
    con = db_con()
    try:
        # With foreign_keys=ON, INSERT OR IGNORE does NOT swallow FK violations
        # (OR IGNORE only covers uniqueness/NOT NULL/CHECK) — a stale category
        # id would now raise IntegrityError and abort the whole save. Callers
        # pass ids captured from UI state, which can go stale if a category was
        # deleted while a dialog sat open, so drop unknown ids up front. Before
        # FK enforcement these inserts silently no-opped; this keeps that
        # forgiving behaviour instead of turning it into a crash.
        _known = {r[0] for r in con.execute("SELECT id FROM categories").fetchall()}
        _dropped = [c for c in category_ids if c not in _known]
        if _dropped:
            _NAGOLog.session(f"[warn] db_set_game_categories: ignoring {len(_dropped)} "
                             f"stale category id(s) {_dropped} for game {game_id}")
        category_ids = [c for c in category_ids if c in _known]
        prev = {
            cid: (pos if pos is not None else 0)
            for cid, pos in con.execute(
                "SELECT category_id, sort_pos FROM game_categories WHERE game_id=?",
                (game_id,)).fetchall()
        }
        con.execute("DELETE FROM game_categories WHERE game_id=?", (game_id,))
        for cid in category_ids:
            if cid in prev:
                # Existing membership — keep the user's manual position.
                con.execute("""
                    INSERT OR IGNORE INTO game_categories (game_id, category_id, sort_pos)
                    VALUES (?, ?, ?)
                """, (game_id, cid, prev[cid]))
            else:
                # New membership — append. The MAX subquery runs after the
                # DELETE above, but this game had no row in `cid` by
                # definition, so the delete can't have lowered the max.
                con.execute("""
                    INSERT OR IGNORE INTO game_categories (game_id, category_id, sort_pos)
                    VALUES (?, ?, (SELECT COALESCE(MAX(sort_pos),0)+1 FROM game_categories WHERE category_id=?))
                """, (game_id, cid, cid))
        con.commit()
    finally:
        con.close()

# ── SteamGridDB Worker ─────────────────────────────────────────────────────────
_ICON_PX = 64      # stored size: crisp at the History list's 28 px up to 2x


def _save_icon_bytes(data: bytes, local_game_id: int, name: str, out=None) -> str:
    """Store an icon (PNG, ICO, JPEG…) as a 64 px square PNG under
    ART_PATH/icons, or at `out` (History keeps its own). ICO files carry
    several sizes; PIL opens the largest. Transparency is kept; a non-square
    icon is centred, not stretched."""
    from .prefix import slugify  # late import: prefix imports this module
    _Img = _pil_image()
    img = _Img.open(io.BytesIO(data))
    try:
        if getattr(img, "format", "") == "ICO" and hasattr(img, "ico"):
            sizes = sorted(img.ico.sizes(), key=lambda s: s[0] * s[1])
            if sizes:
                img.size = sizes[-1]
    except Exception:
        pass
    img = img.convert("RGBA")
    img.thumbnail((_ICON_PX, _ICON_PX),
                  getattr(getattr(_Img, "Resampling", _Img), "LANCZOS"))
    canvas = _Img.new("RGBA", (_ICON_PX, _ICON_PX), (0, 0, 0, 0))
    canvas.paste(img, ((_ICON_PX - img.width) // 2, (_ICON_PX - img.height) // 2), img)
    if out is None:
        out = ART_PATH / "icons" / f"{slugify(name or 'game', fallback='game')}_{local_game_id}.png"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out), "PNG", optimize=True)
    return str(out)
