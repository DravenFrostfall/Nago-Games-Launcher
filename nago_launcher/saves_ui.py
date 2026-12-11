"""ludusavi backup/restore workers, manual backups, the restore picker, save list view and manual paths dialog."""

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QRect, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QSizeGrip, QSizePolicy, QStyle,
    QStyledItemDelegate, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .common import (
    _fmt_stamp_short, _home_short, _human_size, BUILD, LUDUSAVI_BACKUPS,
    LUDUSAVI_BIN, LUDUSAVI_CONFIG_DIR, NAGO_MANUAL_BACKUPS, VERSION,
)
from .logs import _NAGOLog
from .db import db_con, load_config, merge_save_config, save_config
from .theme import _t
from .icons import ph_icon
from .widgets_base import _NAGODialog, LeftDoubleClickList, NAGOMessageBox
from .menus import _make_menu_row, _menu_stylesheet
from .prefix import _current_prefix_base
from .threads import _NAGOThread
from .tools import find_ludusavi
from .saves import (
    _detect_renpy, _find_install_dir, _find_renpy_save_dir_candidates,
    _renpy_save_globs, ludusavi_roots_for_game, resolve_steam_prefix,
)
from . import tooltips as tips


def _renpy_store_save_dir(game_id: int, folder_name: str) -> None:
    """Persist the resolved ~/.renpy/ folder name for a RenPy game."""
    try:
        con = db_con()
        con.execute("UPDATE games SET renpy_save_dir=? WHERE id=?",
                    (folder_name, game_id))
        con.commit()
        con.close()
        _NAGOLog.session(
            f"[renpy] stored save dir '{folder_name}' for game {game_id}"
        )
    except Exception as e:
        _NAGOLog.session(f"[renpy] failed to store save dir for game {game_id}: {e}")

def _write_auto_backup_db(gid: int, title: str, summary: dict) -> None:
    """Write auto-backup result to the games DB row (last_backup, summary, title)."""
    import datetime as _dt
    try:
        stamp    = _fmt_stamp_short(_dt.datetime.now())
        n_files  = summary.get("fileCount", 0)
        total_mb = summary.get("totalBytes", 0) / (1024 * 1024)
        _summary = f"{n_files} file(s) ({total_mb:.1f} MB)"
        con = db_con()
        con.execute(
            "UPDATE games SET last_auto_backup=?, auto_backup_summary=?, ludusavi_title=? WHERE id=?",
            (stamp, _summary, title, gid)
        )
        con.commit()
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[auto-backup] DB write failed for game {gid}: {e}")


# Every find / backup / restore rewrites the ONE shared config.yaml (roots,
# customGames, redirects) and then spawns ludusavi several times against it.
# Two operations overlapping — two games exiting together, or an auto-backup
# landing while the Edit dialog backs up or restores another game — used to
# run ludusavi with the other game's roots or without its restore redirects,
# and could delete each other's .ludusavi.yaml hint. Each worker now holds
# this lock from its config write through its last spawn, so they queue.
# Only worker threads take it; the UI thread never does, so it cannot freeze.
_LUDUSAVI_LOCK = threading.RLock()


def _write_ludusavi_config(roots: list[dict], game: dict | None = None,
                           redirects: list[dict] | None = None):
    """
    Write a minimal config.yaml into LUDUSAVI_CONFIG_DIR so every NAGO ludusavi
    call is fully self-contained (never touches ~/.config/ludusavi). Hand-written
    YAML — no PyYAML dependency. Always writes:
      - roots:   list of store roots for the game (empty list for native)
      - backup:  path → LUDUSAVI_BACKUPS
      - restore: path → LUDUSAVI_BACKUPS

    If game is provided and is a RenPy title (detected by 'renpy/' subfolder),
    also writes a customGames section with glob paths covering the game's save
    directory. This allows ludusavi to back up saves for games not in the
    community manifest, and supplements manifest entries that don't resolve the
    correct save paths for RenPy games.

    redirects (restore retarget): optional list of {source, target} prefix
    remaps written as a `redirects:` section (kind: restore). Used when a
    backup's baked save paths point at a prefix the game no longer uses
    (delete+reinstall → new @id), so restore lands files in the live prefix.
    Config is rewritten fresh per operation, so a redirect never leaks into a
    later backup — no cleanup step needed.
    """
    LUDUSAVI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LUDUSAVI_BACKUPS.mkdir(parents=True, exist_ok=True)

    def _q(s: str) -> str:
        # Double-quote and escape for YAML. Linux paths have no backslashes, but be safe.
        return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines = ["roots:"]
    if roots:
        for r in roots:
            lines.append(f"  - path: {_q(r['path'])}")
            lines.append(f"    store: {r['store']}")
    else:
        lines.append("  []")
    lines.append("backup:")
    lines.append(f"  path: {_q(LUDUSAVI_BACKUPS)}")
    lines.append("restore:")
    lines.append(f"  path: {_q(LUDUSAVI_BACKUPS)}")

    # ── Restore redirects (prefix retarget) ───────────────────────────────────
    if redirects:
        lines.append("redirects:")
        for rd in redirects:
            lines.append("  - kind: restore")
            lines.append(f"    source: {_q(rd['source'])}")
            lines.append(f"    target: {_q(rd['target'])}")

    # ── RenPy custom save paths ───────────────────────────────────────────────
    # Only written when the game is detected as RenPy AND we have glob paths.
    # The customGames entry tells ludusavi exactly where saves live without any
    # community manifest entry required. Harmless if globs match nothing.
    _custom_written = False
    if game:
        exe   = (game.get("exe_path") or "").strip()
        title = (game.get("name") or "").strip()
        if title and exe and _detect_renpy(exe):
            custom_globs = _renpy_save_globs(game)
            if custom_globs:
                _custom_written = True
                lines.append("customGames:")
                lines.append(f"  - name: {_q(title)}")
                lines.append("    files:")
                for g in custom_globs:
                    lines.append(f"      - {_q(g)}")
                _NAGOLog.session(
                    f"[ludusavi] RenPy detected for '{title}', "
                    f"wrote {len(custom_globs)} custom glob(s)"
                )

    _NAGOLog.session(
        f"[ludusavi][config] game={game.get('name') if game else '?'}  "
        f"type={game.get('game_type') if game else '?'}  "
        f"roots={len(roots)}  "
        f"customGames={'yes' if _custom_written else 'no'}"
    )
    for r in roots:
        _NAGOLog.session(f"[ludusavi][config]   root store={r['store']} path={r['path']}")
    # Write-then-rename: the version-list and size workers read this file
    # without taking the lock, and must never catch it half-written.
    _cfg = LUDUSAVI_CONFIG_DIR / "config.yaml"
    _tmp = LUDUSAVI_CONFIG_DIR / "config.yaml.new"
    _tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(_tmp, _cfg)


def _ludusavi_sanitize_title(title: str) -> str:
    """Mirror ludusavi's backup-folder naming: invalid filename characters are
    replaced with '_'. Used only as a first guess for the backup folder — the
    result is always verified against the filesystem (with a scan fallback), so
    an imperfect match here is self-correcting."""
    invalid = '\\/:*?"<>|\0'
    name = "".join("_" if c in invalid else c for c in title)
    return name.rstrip(" .")   # ludusavi trims trailing spaces/dots


def _db_load_game(game_id) -> dict:
    """Re-read a game row from the DB by id. Returns a fresh dict, or empty dict on failure.
    Used by backup/restore workers to get the latest exe_path regardless of UI state."""
    if not game_id:
        return {}
    try:
        con = db_con()
        cols = [d[0] for d in con.execute("SELECT * FROM games LIMIT 0").description]
        row  = con.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        con.close()
        if row:
            return dict(zip(cols, row))
    except Exception as e:
        _NAGOLog.session(f"[warn][ludusavi] _db_load_game({game_id}): {e}")
    return {}


# Marker comment written as the first line of every .ludusavi.yaml NAGO creates.
# Ludusavi's YAML parser ignores comment lines, so this is invisible to it but
# lets NAGO tell its own files apart from developer- or user-supplied manifests.
# We only ever overwrite or delete files carrying this marker.
_NAGO_MANIFEST_MARKER = "# nago-launcher-managed"


def _is_nago_manifest(path: Path) -> bool:
    """True if the .ludusavi.yaml at path was written by NAGO (carries our
    marker comment). False for missing files or foreign (dev/user) manifests."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            head = f.read(256)
        return _NAGO_MANIFEST_MARKER in head
    except Exception:
        return False


def _sweep_orphan_manifest(install_dir: str):
    """Delete a NAGO-marked .ludusavi.yaml left behind by a crashed prior run,
    BEFORE gathering candidates, so a stale orphan can't influence find. Never
    touches a foreign (non-NAGO) manifest."""
    if not install_dir:
        return
    try:
        target = Path(install_dir) / ".ludusavi.yaml"
        if target.exists() and _is_nago_manifest(target):
            target.unlink(missing_ok=True)
            _NAGOLog.session(f"[ludusavi] swept orphan NAGO manifest: {target}")
    except Exception as e:
        _NAGOLog.session(f"[warn][ludusavi] orphan sweep failed: {e}")


def _write_secondary_manifest(install_dir: str, title, folder_name: str) -> Path | None:
    """
    Write a .ludusavi.yaml secondary manifest into the game's install dir.

    Ludusavi auto-detects this file at <base>/.ludusavi.yaml and merges it onto
    the primary manifest BY TITLE KEY. For each title, we declare that its
    installDir is <folder_name> — overriding whatever installDir the primary
    manifest specifies. This lets <base> (= <root>/<installDir>) resolve to the
    actual on-disk folder even when it's been renamed, so the primary entry's
    real save paths resolve against the renamed folder.

    CRITICAL: each title MUST be the canonical manifest title (e.g. the value
    returned by `find`), NOT the folder name. Keying on the folder name creates
    a brand-new, save-less entry that merges with nothing and resolves nothing.

    `title` may be a single string or a list of strings (e.g. base game +
    special edition that share a folder). All listed titles get the same
    installDir override.

    Foreign-manifest safety: if a .ludusavi.yaml already exists and was NOT
    written by NAGO (no marker), it's developer- or user-supplied — we leave it
    untouched, write nothing, and return None so the caller won't delete it.
    Ludusavi uses the existing one. (A bundled manifest sits inside the folder
    and already resolves <base> for its own titles, so the rename is moot there;
    the limitation is only if NAGO backs up under a different title than the
    bundled manifest declares.)

    Returns the Path NAGO wrote (carrying the marker), or None if writing was
    skipped (foreign file present) or failed.
    """
    titles = [title] if isinstance(title, str) else list(title or [])
    titles = [t for t in titles if t]
    if not install_dir or not titles or not folder_name:
        return None
    # Game folder gone (uninstalled, drive not mounted): no hint to give, and
    # nothing inside it to find. Skip quietly instead of warning.
    if not Path(install_dir).is_dir():
        return None
    target = Path(install_dir) / ".ludusavi.yaml"
    # Respect a foreign manifest: present and not ours → don't touch it.
    if target.exists() and not _is_nago_manifest(target):
        _NAGOLog.session(
            f"[ludusavi] existing non-NAGO .ludusavi.yaml at {target} — using as-is"
        )
        return None
    try:
        # Single-quoted YAML strings avoid issues with colons/special chars.
        def _yml_str(s: str) -> str:
            # Double-quote and escape for YAML safety.
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        blocks = [f"{_NAGO_MANIFEST_MARKER} v{VERSION} ({BUILD})\n"]
        for t in titles:
            blocks.append(
                f"{_yml_str(t)}:\n"
                f"  installDir:\n"
                f"    {_yml_str(folder_name)}: {{}}\n"
            )
        target.write_text("".join(blocks), encoding="utf-8")
        return target
    except Exception as e:
        _NAGOLog.session(f"[warn][ludusavi] secondary manifest write failed: {e}")
        return None


def _remove_secondary_manifest(path: Path | None):
    """Safely remove a NAGO-written secondary manifest. Re-checks the marker at
    delete time and refuses to unlink anything that isn't ours — guards against
    a foreign manifest having appeared at the path after we wrote."""
    if path is None:
        return
    try:
        if path.exists() and not _is_nago_manifest(path):
            _NAGOLog.session(
                f"[ludusavi] refusing to delete non-NAGO manifest at {path}"
            )
            return
        path.unlink(missing_ok=True)
    except Exception as e:
        _NAGOLog.session(f"[warn][ludusavi] secondary manifest removal failed: {e}")


def _ludusavi_manifest_exists() -> bool:
    """True if the primary manifest (manifest.yaml) has been downloaded into our
    private config dir. Ludusavi stores manifest.yaml alongside config.yaml."""
    try:
        return (LUDUSAVI_CONFIG_DIR / "manifest.yaml").is_file()
    except Exception:
        return False


# The game-save database (manifest) is refreshed at most once a week, and
# only when ludusavi is running anyway; Settings › Ludusavi › Check refreshes
# it on demand. The marker's mtime is the last refresh NAGO asked for.
_LUD_MANIFEST_MAX_AGE = 7 * 86400
_LUD_MANIFEST_MARK = LUDUSAVI_CONFIG_DIR / ".nago-manifest-checked"
_lud_manifest_lock = threading.Lock()


def _ludusavi_manifest_mark_now():
    try:
        LUDUSAVI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _LUD_MANIFEST_MARK.touch()
    except OSError:
        pass


def _ludusavi_manifest_due() -> bool:
    """True when the manifest hasn't been refreshed for a week. Claims the
    refresh (stamps the marker first), so the other ludusavi calls of the
    same operation — a backup spawns several — don't each try again."""
    with _lud_manifest_lock:
        try:
            last = _LUD_MANIFEST_MARK.stat().st_mtime
        except OSError:
            # No marker yet: the manifest's own date is the baseline.
            try:
                last = (LUDUSAVI_CONFIG_DIR / "manifest.yaml").stat().st_mtime
            except OSError:
                last = 0.0
        if time.time() - last < _LUD_MANIFEST_MAX_AGE:
            return False
        _ludusavi_manifest_mark_now()
        return True


def _ludusavi_base_cmd() -> list:
    """
    Common prefix for every ludusavi call: the binary + our private config dir.

    Manifest-update policy (the find/verify/backup hot path can spawn ludusavi
    3-6 times per operation, and every spawn would otherwise pay an implicit
    manifest-staleness check — a file stat plus, on the 24h boundary, a network
    round-trip mid-backup):

      • Manifest already on disk → --no-manifest-update. Skip the implicit check
        entirely — except once a week (_ludusavi_manifest_due), when that one
        call gets --try-manifest-update instead: a refresh that can't fail the
        operation (offline = carry on with the current data). Settings ›
        Ludusavi › Check also refreshes it.
      • No manifest yet (first run) → --try-manifest-update. Bootstrap it so
        commands don't fail for lack of data, while a transient network error
        doesn't abort the operation.

    --no-manifest-update would itself fail if no manifest existed, which is why
    the bootstrap branch is required rather than always passing --no-...
    """
    # find_ludusavi(): NAGO's copy first, else the system one. This used to be
    # LUDUSAVI_BIN outright, so a distro-installed ludusavi passed every
    # "is it installed" check and then every command ran a missing file.
    base = [find_ludusavi() or str(LUDUSAVI_BIN), "--config", str(LUDUSAVI_CONFIG_DIR)]
    if _ludusavi_manifest_exists():
        base.append("--try-manifest-update" if _ludusavi_manifest_due()
                    else "--no-manifest-update")
    else:
        base.append("--try-manifest-update")
    return base


def _run_ludusavi_json(args: list, timeout: int = 300, tag: str = "") -> tuple[dict, str]:
    """
    Run a ludusavi --api command and parse its JSON stdout.
    Returns (parsed_dict, error_str). error_str is '' on success. On a non-zero exit
    with no JSON (e.g. find with no matches), parsed_dict is {} and error_str carries
    the human-readable stderr.

    `tag` names the step making the call; callers pass it for readability.
    It has no effect on the command run.
    """
    try:
        proc = subprocess.run(
            _ludusavi_base_cmd() + list(args),
            capture_output=True, text=True, timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        if out:
            try:
                return json.loads(out), ""
            except Exception:
                # Some error conditions print non-JSON; fall through to stderr.
                pass
        err = (proc.stderr or "").strip() or f"ludusavi exited with code {proc.returncode}"
        return {}, err
    except subprocess.TimeoutExpired:
        return {}, "ludusavi timed out."
    except Exception as e:
        return {}, str(e)


class LudusaviFindWorker(_NAGOThread):
    """
    Resolve a NAGO game to one or more BACKABLE Ludusavi manifest titles.

    The key insight (learned from Metro Exodus): a single GOG ID can map to
    multiple manifest entries (e.g. "Metro Exodus" and "Metro Exodus Enhanced
    Edition"), and only some of them have an `installDir` that lets ludusavi
    resolve <base>. The GOG-ID lookup alone stops at the first match, which may
    be the entry that CAN'T back up. So we:

      1. Gather ALL candidate titles for the game:
           - Steam: --steam-id (+ name, with --multiple)
           - GOG:   --multiple --gog-id <id> "<name>"  (surfaces every entry
                    sharing the ID, not just the first)
           - else:  exact name, then --normalized, then --fuzzy
      2. Verify each candidate by running `backup --preview` and keeping only
         those that actually resolve save files.
      3. Emit the verified set. Multiple survivors → back them all up (each
         lands in its own title-keyed folder under the backups dir).

    Signals:
      resolved(list)   — one or more verified-backable titles; proceed to backup
      candidates(list) — titles exist in the manifest but NONE resolved files;
                         let the user pick / confirm manually
      failed(str)      — nothing matched in the manifest at all
    """
    resolved   = pyqtSignal(list)       # list[str] of backable titles
    candidates = pyqtSignal(list)       # list[str] of manifest titles, unverified
    failed     = pyqtSignal(str)

    def __init__(self, game: dict, parent=None):
        super().__init__(parent)
        self._game = dict(game)
        # Set True only when this run resolved a SINGLE title unambiguously
        # (one candidate survived verify). The backup handler reads this after
        # a successful backup to decide whether to cache the title to the DB so
        # future backups can use the stored-title shortcut. Never set for the
        # ambiguous/multi-title path — those go through the manual picker, which
        # does its own (authoritative) caching.
        self.autocacheable = False
        # Set True when find concludes the game has no usable manifest entry:
        # either _gather_candidates returned nothing (hard miss), OR the only
        # candidates came from the weak fuzzy step and none resolved saves
        # (garbage matches). Read by the failed-handlers to auto-disable per-game
        # "Use Ludusavi". Stays False for exceptions (transient ludusavi errors)
        # and for candidates from trustworthy steps that resolved no saves (a
        # real in-manifest game may simply not be played yet), so neither
        # transient case ever flips the toggle.
        self.find_miss = False
        # True when the surviving candidate set came from the fuzzy step (6),
        # the weakest signal. Lets the verify loop tell garbage fuzzy matches
        # (disable) apart from a real ID/name/folder match awaiting its first
        # save (keep ludusavi on). Set in _gather_candidates.
        self._candidates_were_fuzzy = False

    def run(self):
        # Serialised: see _LUDUSAVI_LOCK.
        with _LUDUSAVI_LOCK:
            self._run_locked()

    def _run_locked(self):
        try:
            gt   = (self._game.get("game_type") or "").strip()
            name = (self._game.get("name") or "").strip()

            # If a title was previously confirmed for this game, skip find
            # entirely and go straight to backup — the stored-title shortcut.
            # Written either by the manual picker (trilogy disambiguation) or
            # auto-cached after a clean single-title backup.
            #
            # Self-heal: the shortcut is only safe while the stored title still
            # resolves saves. A folder rename or manifest change can make it
            # stale. So before trusting it, do ONE cheap preview; if it resolves
            # nothing, drop the shortcut and fall through to a full find. Cost:
            # one wasted preview on the rare stale case. Benefit: the shortcut
            # can never silently back up against a dead title.
            stored_title = (self._game.get("ludusavi_title") or "").strip()
            if stored_title:
                roots = ludusavi_roots_for_game(self._game)
                _write_ludusavi_config(roots, game=self._game)
                # Self-heal: verify stored title WITHOUT a secondary manifest, and
                # scope-check the returned file paths against THIS game's territory.
                #
                # Problem: the shared library root (store: other, library parent)
                # covers all siblings. A wrong sibling title resolves saves via the
                # primary manifest — its installDir exists in the library — so a
                # plain _title_has_saves() always returns True for any sibling.
                #
                # Fix: inspect WHERE the saves are. A sibling title finds saves in
                # a different install folder. Checking that at least one found path
                # is under this game's own install dir or prefix correctly rejects
                # sibling titles → self-heal invalidates → full find re-runs.
                _sh_install = ""
                _sh_exe = (self._game.get("exe_path") or "").strip()
                if _sh_exe and gt in ("gog", "proton"):
                    _sh_install = _find_install_dir(_sh_exe)
                _sh_prefix = next(
                    (r["path"] for r in roots if r["store"] == "otherWine"), ""
                )
                _NAGOLog.session(
                    f"[ludusavi][find] self-heal check: title='{stored_title}'"
                    f"  install={_sh_install!r}  prefix={_sh_prefix!r}"
                )
                _still_valid = self._title_saves_in_territory(
                    stored_title, _sh_install, _sh_prefix
                )
                if _still_valid and getattr(self, "_sh_unverified", False):
                    # The folder exists but holds no saves to check the title
                    # against — keep it, and say what was actually seen.
                    _NAGOLog.session(f"[ludusavi][find] stored title '{stored_title}': "
                                     "no saves on disk to check it against — keeping it")
                if _still_valid:
                    if not getattr(self, "_sh_unverified", False):
                        _NAGOLog.session(f"[ludusavi][find] stored title still valid: '{stored_title}'")
                    self.resolved.emit([stored_title])
                    return
                if getattr(self, "_sh_no_files", False):
                    # No saves on disk right now. The stored title names the
                    # backup folder — wiping it here made the card read "None
                    # yet" and greyed out Restore while the backups sat on
                    # disk (native and Steam games, exactly when the saves
                    # are gone and a restore is wanted). Re-find for this run
                    # only; a find that resolves a title re-caches it anyway.
                    _NAGOLog.session(
                        f"[ludusavi][find] stored title '{stored_title}' resolves no "
                        "saves right now — keeping it, re-finding for this run"
                    )
                    self._game["ludusavi_title"] = ""
                else:
                    _NAGOLog.session(
                        f"[ludusavi][find] stored title '{stored_title}' failed territory check — "
                        "invalidating and re-finding"
                    )
                    self._invalidate_stored_title()
                # fall through to full find below

            # ── Resolve install dir / folder name (used by both gather + verify)
            exe = (self._game.get("exe_path") or "").strip()
            _install_dir = ""
            _folder_name = ""
            if exe and gt in ("gog", "proton"):
                _install_dir = _find_install_dir(exe)
                _folder_name = Path(_install_dir).name if _install_dir else ""
                # Clear any NAGO-marked manifest a crashed prior run left behind,
                # before gather, so a stale orphan can't influence find. Foreign
                # (dev/user) manifests are never touched.
                _sweep_orphan_manifest(_install_dir)

            # ── Gather candidates WITHOUT a secondary manifest ─────────────────
            # No manifest is active here, so the folder-name search steps match
            # only genuine primary-manifest titles (a real title that happens to
            # equal the folder name) — never a self-referential entry we planted.
            # For a randomly-renamed folder those steps correctly find nothing,
            # and resolution comes from the ID / NAGO-name steps.
            candidates = self._gather_candidates(gt, name, _folder_name)
            if not candidates:
                # ── RenPy fallback ────────────────────────────────────────
                # Game not in manifest but has a RenPy customGames entry in
                # config.yaml — use the NAGO title directly as the key.
                _rp_exe = (self._game.get("exe_path") or "").strip()
                if name and _rp_exe and _detect_renpy(_rp_exe):
                    _rp_cands = _find_renpy_save_dir_candidates(self._game)
                    if len(_rp_cands) > 1:
                        # Ambiguous — can't resolve without UI; treat as failed.
                        pass
                    else:
                        # Auto-store single candidate so future runs skip the scan.
                        if len(_rp_cands) == 1:
                            gid = self._game.get("id")
                            if gid and not (self._game.get("renpy_save_dir") or "").strip():
                                _renpy_store_save_dir(gid, _rp_cands[0])
                                self._game = dict(self._game, renpy_save_dir=_rp_cands[0])
                        if _renpy_save_globs(self._game):
                            _NAGOLog.session(
                                f"[ludusavi][find] no manifest entry for '{name}' "
                                "but RenPy detected — using NAGO title as customGames key"
                            )
                            self.autocacheable = True
                            self.resolved.emit([name])
                            return
                self.find_miss = True   # genuine case-#1 miss: not in manifest
                self.failed.emit(
                    f'No Ludusavi manifest entry found for "{name or "this game"}".\n\n'
                    'You can enter the exact PCGamingWiki title manually.'
                )
                return

            # ── Verify with a secondary manifest keyed on the RESOLVED titles ──
            # Map every candidate title → actual folder name as installDir. Now a
            # `backup --preview <title>` resolves <base> to the real (possibly
            # renamed) folder and the primary entry's save paths resolve against
            # it. Whichever candidates have real saves in this folder survive.
            # Siblings sharing a folder both survive → ambiguous picker (unchanged
            # trilogy behaviour). Removed in the finally block.
            roots = ludusavi_roots_for_game(self._game)
            _write_ludusavi_config(roots, game=self._game)
            _secondary: Path | None = None
            if _install_dir and _folder_name:
                _secondary = _write_secondary_manifest(
                    _install_dir, candidates, _folder_name
                )
            try:
                backable = []
                for title in candidates:
                    if self._title_has_saves(title):
                        backable.append(title)
            finally:
                _remove_secondary_manifest(_secondary)

            if len(backable) == 1:
                # Exactly one title resolved saves — unambiguous. Safe to cache
                # to the DB after a successful backup so the next backup uses the
                # stored-title shortcut (self-healing if it later goes stale).
                self.autocacheable = True
                self.resolved.emit(backable)
            elif len(backable) > 1:
                # Multiple titles resolved saves (e.g. trilogy siblings sharing
                # a save folder). Can't auto-pick safely — let the user choose.
                # The picker will store the confirmed title so this only happens
                # once per game.
                _NAGOLog.session(f"[ludusavi][find] ambiguous: {backable} — sending to picker")
                self.candidates.emit(backable)
            else:
                # No title resolved files.
                # ── RenPy fallback ────────────────────────────────────
                # Manifest found candidates but none resolved saves via
                # standard paths. If this is a RenPy game with known save
                # globs, use the NAGO title as the customGames key instead.
                _rp_exe2 = (self._game.get("exe_path") or "").strip()
                if name and _rp_exe2 and _detect_renpy(_rp_exe2) and _renpy_save_globs(self._game):
                    _NAGOLog.session(
                        f"[ludusavi][find] manifest candidates didn't resolve for '{name}' "
                        "but RenPy detected — using NAGO title as customGames key"
                    )
                    self.autocacheable = True
                    self.resolved.emit([name])
                else:
                    # Candidates existed but NONE resolved real saves.
                    _NAGOLog.session(
                        f"[ludusavi][find] candidates found but none resolved saves "
                        f"for '{name}' — discarding {candidates} and going manual"
                    )
                    if self._candidates_were_fuzzy:
                        # Source was the weak fuzzy step (e.g. "Hellboy" for
                        # "Hold Me Tight" sharing a word) — wrong games, not a
                        # real in-manifest title. Treat as a genuine miss so the
                        # handlers auto-disable Use Ludusavi, same as a hard miss.
                        self.find_miss = True
                        self.failed.emit(
                            f'No matching Ludusavi save data for '
                            f'"{name or "this game"}".'
                        )
                    else:
                        # Source was a trustworthy step (ID / name / folder) but
                        # nothing resolved — likely a real game whose save just
                        # doesn't exist yet. Stay on ludusavi; fall through to a
                        # manual raw-copy this time without disabling the toggle.
                        self.candidates.emit([])
        except Exception as e:
            self.failed.emit(str(e))

    def _gather_candidates(self, gt: str, name: str, folder_name: str = "") -> list:
        """Collect all plausible manifest titles for this game, in priority order,
        de-duplicated. Runs with NO secondary manifest active, so every match is
        against the genuine primary manifest.

        Search order (curated signal first, random-folder signal last):
          1. Steam/GOG ID lookup (strongest — near-unambiguous)
          2. Exact match on NAGO name (curated, trustworthy)
          3. Normalized match on NAGO name
          4. Exact match on folder name (only hits when the folder equals a real
             title; for a randomly-renamed folder this correctly finds nothing)
          5. Normalized match on folder name
          6. Fuzzy on NAGO name (broadest, last resort — fuzzy only on the
             curated name; a random folder name has no signal to fuzzy-match)

        Each step short-circuits: the first non-empty result wins. The name block
        precedes the folder block so a renamed folder can't short-circuit on a
        self-match before the curated name is tried.
        """
        from .stores import resolve_gog_id  # late import: stores imports this module
        out = []
        _tag = f"[ludusavi][find][{name!r}]"

        def _add(titles):
            for t in titles:
                if t and t not in out:
                    out.append(t)


        # 1. Store ID lookup
        if gt == "steam":
            appid = (self._game.get("exe_path") or "").strip()
            if appid:
                args = ["--multiple", "--steam-id", appid]
                if name:
                    args.append(name)
                data, _ = self._find(args)
                _add(self._extract_titles(data))
                if out:
                            return out
    
        # Branch on HAVING an id, not on game_type == "gog": a GOG Linux build
        # is typed "native" but still carries a gog_id, and --gog-id is a far
        # better match key than the name (resolve_gog_id returns "" for
        # everything else, so non-GOG games skip this unchanged).
        gog_id = resolve_gog_id(self._game)
        if gog_id:
            args = ["--multiple", "--gog-id", gog_id]
            if name:
                args.append(name)
            data, _ = self._find(args)
            _add(self._extract_titles(data))
            if out:
                return out
    
        # 2. Exact match on NAGO name
        if name:
            data, _ = self._find([name])
            _add(self._extract_titles(data))
            if out:
                    return out

            # 3. Normalized on NAGO name
            data, _ = self._find(["--multiple", "--normalized", name])
            _add(self._extract_titles(data))
            if out:
                    return out

        # 4. Exact match on folder name
        if folder_name:
            data, _ = self._find([folder_name])
            _add(self._extract_titles(data))
            if out:
                    return out

            # 5. Normalized match on folder name
            data, _ = self._find(["--multiple", "--normalized", folder_name])
            _add(self._extract_titles(data))
            if out:
                    return out

        if not name:
            return out

        # 6. Fuzzy on NAGO name — last resort. No score threshold: the old 0.90
        # threshold had a broken fallback (return-all when nothing passed it),
        # causing inconsistent behaviour. Instead we cap at top 15 by score,
        # which is the real protection against verifying 70+ candidates.
        data, _ = self._find(["--multiple", "--fuzzy", name])
        fuzzy_titles = self._extract_titles_fuzzy(data)
        _NAGOLog.session(
            f"{_tag} step 6 (fuzzy): {len(fuzzy_titles)} candidate(s): {fuzzy_titles}"
        )
        if fuzzy_titles:
            self._candidates_were_fuzzy = True   # weakest signal — see find_miss
        _add(fuzzy_titles)
        return out

    def _invalidate_stored_title(self):
        """Clear the cached ludusavi_title for this game in the DB. Called when
        the stored-title shortcut's self-heal preview resolves no saves, so the
        next backup re-finds from scratch instead of trusting a dead title."""
        gid = self._game.get("id")
        if not gid:
            return
        try:
            con = db_con()
            con.execute("UPDATE games SET ludusavi_title='' WHERE id=?", (gid,))
            con.commit()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[warn][ludusavi] _invalidate_stored_title: {e}")
        # Also clear it from the in-memory game copy so nothing downstream
        # in this same run re-reads the stale value.
        self._game["ludusavi_title"] = ""

    def _title_has_saves(self, title: str) -> bool:
        """Run a backup preview for one title; True if it resolves ≥1 file.

        This method itself injects no manifest — but the caller writes a
        secondary manifest (keyed on the resolved candidate titles, with the
        actual folder as installDir) and keeps it active across the verify loop,
        so `<base>` resolves to the real on-disk folder even when renamed. If
        sibling titles genuinely share a folder, more than one will pass here;
        that ambiguity is resolved by the manual picker, not suppressed.
        """
        data, _ = _run_ludusavi_json(
            ["backup", "--api", "--preview", title], timeout=120
        )
        if not isinstance(data, dict):
            return False
        games = data.get("games", {}) or {}
        for entry in games.values():
            if isinstance(entry, dict) and (entry.get("files") or {}):
                return True
        return False

    def _title_saves_in_territory(self, title: str,
                                    install_dir: str, prefix_dir: str) -> bool:
        """Like _title_has_saves but also verifies that the found save files
        actually live inside THIS game's territory (install folder or prefix).

        Used for self-heal validation only. A sibling title will find saves
        via the shared library root, but the files will be in a different
        install folder — failing the territory check triggers invalidation.

        Falls back to plain existence check when no territory is known
        (native / steam games, or install_dir not resolved).
        """
        data, _ = _run_ludusavi_json(
            ["backup", "--api", "--preview", title], timeout=120
        )
        if not isinstance(data, dict):
            return False
        games = data.get("games", {}) or {}
        all_paths = []
        for entry in games.values():
            if isinstance(entry, dict):
                all_paths.extend((entry.get("files") or {}).keys())
        if not all_paths:
            # Preview returned nothing — likely because the prefix doesn't exist
            # yet (game never launched) so the otherWine root is missing and
            # ludusavi can't resolve in-prefix saves. If install_dir exists we
            # can't rule the title invalid, so treat as unverifiable → True.
            if install_dir and Path(install_dir).is_dir():
                self._sh_unverified = True
                return True
            # Native / Steam: nothing found is "no saves at the moment", not
            # evidence of a wrong title. Flagged so run() re-finds WITHOUT
            # wiping the stored title (see there).
            self._sh_no_files = True
            return False
        # Build the territory list from what we know about this game.
        territories = []
        if install_dir:
            try:
                territories.append(Path(install_dir).resolve())
            except Exception:
                pass
        if prefix_dir:
            try:
                territories.append(Path(prefix_dir).resolve())
            except Exception:
                pass
        if not territories:
            # No territory info — fall back to plain existence check.
            return True
        # At least one save path must be inside one of our territories.
        for raw_path in all_paths:
            try:
                p = Path(raw_path).resolve()
                if any(p.is_relative_to(t) for t in territories):
                    return True
            except Exception:
                continue
        return False

    def _find(self, extra: list) -> tuple[dict, str]:
        return _run_ludusavi_json(["find", "--api"] + extra, timeout=60)

    @staticmethod
    def _extract_titles(data: dict) -> list:
        """
        Extract game title strings from a ludusavi --api JSON response.

        The `find --api` response wraps results under a "games" key, mirroring
        backup/restore output. We also handle the edge case where the payload IS
        itself a title→object map (older ludusavi builds without the wrapper).
        """
        if not isinstance(data, dict):
            return []
        games = data.get("games")
        if isinstance(games, dict):
            return list(games.keys())
        if isinstance(games, list):
            out = []
            for g in games:
                if isinstance(g, dict):
                    t = g.get("name") or g.get("title")
                    if t:
                        out.append(t)
            return out
        # Fallback: top-level dict that looks like title→object (no "games" wrapper).
        _skip = {"overall", "errors", "cloudConflict", "cloudSyncFailed"}
        if data and all(isinstance(v, dict) for k, v in data.items() if k not in _skip):
            return [k for k in data.keys() if k not in _skip]
        return []

    @staticmethod
    def _extract_titles_fuzzy(data: dict, threshold: float = 0.6) -> list:
        """Return fuzzy-search titles scoring >= threshold, sorted descending, capped at 15.

        threshold=0.6 filters garbage matches (e.g. "Hellboy: Dogs of the Night"
        appearing for "Hold Me Tight All Night" because they share the word "Night").
        Returning [] when nothing clears the bar is correct — it causes the backup
        flow to fall through to manual raw-copy rather than presenting useless choices.

        Falls back to unsorted full list when no score data present (older
        ludusavi builds that don't emit a 'score' field).
        """
        if not isinstance(data, dict):
            return []
        games = data.get("games")
        if not isinstance(games, dict):
            return []
        scored = [(title, entry.get("score"))
                  for title, entry in games.items()
                  if isinstance(entry, dict)]
        if any(s is not None for _, s in scored):
            scored_known = [(t, s) for t, s in scored if (s or 0.0) >= threshold]
            scored_known.sort(key=lambda x: x[1], reverse=True)
            return [t for t, _ in scored_known[:15]]
        # No score data (older ludusavi build) — return all unsorted.
        return [t for t, _ in scored]


class LudusaviBackupWorker(_NAGOThread):
    """
    Back up one game's saves.

    Steps:
      1. Build the root list for this game type and write config.yaml.
      2. Run `backup --api --force <title>`.
      3. Parse the JSON response and emit done(summary) or failed(msg).

    The `title` passed in MUST come from LudusaviFindWorker — never from a
    DB cache. The result-key lookup scans ALL keys in the games dict rather
    than matching self._title literally, so aliases resolved by ludusavi
    (e.g. "Civ V" → "Sid Meier's Civilization V") still produce a valid count.
    """
    progress = pyqtSignal(str)
    done     = pyqtSignal(dict)
    failed   = pyqtSignal(str)

    def __init__(self, game: dict, title: str, backup_root: str = "", parent=None):
        super().__init__(parent)
        self._game  = dict(game)
        self._title       = title
        self._backup_root = backup_root

    @staticmethod
    def _count_preview_files(data: dict) -> int:
        """Return total file count from a backup --preview --api response."""
        games = (data.get("games") or {}) if isinstance(data, dict) else {}
        return sum(
            len((entry.get("files") or {}))
            for entry in games.values()
            if isinstance(entry, dict)
        )

    def run(self):
        # Serialised: see _LUDUSAVI_LOCK.
        with _LUDUSAVI_LOCK:
            self._run_locked()

    def _run_locked(self):
        try:
            self.progress.emit("Preparing…")
            _nago_name = (self._game.get("name") or "").strip()
            _gt        = (self._game.get("game_type") or "").strip()
            _exe       = (self._game.get("exe_path") or "").strip()

            roots = ludusavi_roots_for_game(self._game)
            _write_ludusavi_config(roots, game=self._game)

            # (A `backup --preview` used to run here and its result was never
            # read — one whole ludusavi spawn per backup for nothing. The find
            # step has already previewed this title.)
            secondary_manifest: Path | None = None

            # ── Secondary manifest (unconditional) ────────────────────────────
            gt  = _gt
            exe = _exe
            if exe and gt in ("gog", "proton"):
                install_dir = _find_install_dir(exe)
                folder_name = Path(install_dir).name if install_dir else ""
                if install_dir and folder_name:
                    secondary_manifest = _write_secondary_manifest(
                        install_dir, self._title, folder_name
                    )


            # ── Phase 3: real backup ───────────────────────────────────────────
            self.progress.emit("Backing up…")
            try:
                # --full-limit 100: keep up to 100 versioned full backups per
                # game and let ludusavi prune older ones automatically. Without
                # it, --force overwrites the single backup every time — a bad
                # save could clobber a good one with no recovery. 100 is a soft
                # cap (nobody hits it) that still bounds unlimited growth.
                # Restore currently grabs latest; a version-picker (restore
                # --backup <ID> from the `backups` command) is the next step.
                data, err = _run_ludusavi_json(
                    ["backup", "--api", "--force", "--full-limit", "100"]
                    + (["--path", self._backup_root] if self._backup_root else [])
                    + [self._title], timeout=600, tag="backup:WRITE",
                )
            finally:
                _remove_secondary_manifest(secondary_manifest)

            if not data:
                _NAGOLog.session(f"[ludusavi][backup] FAILED: {err!r}")
                self.failed.emit(err or "Backup produced no output.")
                return
            overall = data.get("overall", {}) or {}
            games   = data.get("games",   {}) or {}

            # Count files across ALL matched game entries (handles alias resolution).
            total_files = sum(
                len((entry.get("files") or {}))
                for entry in games.values()
                if isinstance(entry, dict)
            )
            summary = {
                "processedGames": overall.get("processedGames", 0),
                "totalBytes":     overall.get("totalBytes", 0),
                "fileCount":      total_files,
                "anyFailed":      bool((data.get("errors") or {}).get("someGamesFailed", False)),
                "resolvedTitle":  self._title,
            }
            self.done.emit(summary)
        except Exception as e:
            _NAGOLog.session(f"[ludusavi][backup] EXCEPTION: {e}")
            self.failed.emit(str(e))


def _map_restore_target(path: str, redirects: list[dict]) -> str:
    """Apply the same source→target prefix rewrite ludusavi will apply, so NAGO
    can reason about where a file WILL land without asking ludusavi again.
    Paths not under any redirect source are returned unchanged — that covers
    native games (no prefix at all), off-prefix store roots, and the normal
    unchanged-prefix case."""
    for rd in redirects or []:
        src = (rd.get("source") or "").rstrip("/")
        tgt = (rd.get("target") or "").rstrip("/")
        if src and tgt and (path == src or path.startswith(src + "/")):
            return tgt + path[len(src):]
    return path


def _restore_prefix_base(game: dict) -> str:
    """Where this game's Wine saves live NOW: the folder holding drive_c, used
    as the redirect target when a backup's baked paths point elsewhere.

      • proton / gog : NAGO's prefix for the game (its prefix_path override,
                       else the derived one). A real nested pfx/ (a Steam-style
                       folder picked as the prefix) is the drive_c holder; umu's
                       pfx -> . symlink is not.
      • steam        : Steam's own compatdata/<appid>/pfx, if it exists. Never
                       a NAGO prefix — this used to fall through to one, so a
                       Steam restore "succeeded" into a folder nothing reads.
      • anything else: '' (no prefix → no redirect)."""
    gt = (game.get("game_type") or "").strip()
    if gt in ("proton", "gog"):
        base = _current_prefix_base(game)
        if not base:
            return ""
        nested = Path(base) / "pfx"
        if nested.is_dir() and not nested.is_symlink():
            return str(nested)
        return base
    if gt == "steam":
        pfx = resolve_steam_prefix((game.get("exe_path") or "").strip())
        return str(pfx) if pfx else ""
    return ""


def _probe_restore_plan(game: dict, title: str, restore_root: str = "",
                        backup_id: str = "", tag: str = "plan") -> dict:
    """Ask ludusavi what a restore of this title WOULD do, and derive the whole
    plan from that one answer.

    Returns:
        ok          -> the preview produced a usable payload
        baked       -> every absolute path recorded in the backup
        redirects   -> prefix retarget entries (may be empty)
        targets     -> baked paths after the redirect rewrite: where files land
        changes     -> ludusavi's per-target change tag, keyed by target path
        prefix_base -> the game's current prefix base ("" for native/no-prefix)
        n_files     -> how many files the restore resolves

    This deliberately asks about RESTORE, not backup. A `backup --preview`
    answers "do save files exist in the live prefix right now", which is a
    different question and is legitimately 0 whenever you restore into a fresh
    prefix — the exact case restoring exists for. `n_files` here is evidence
    about the operation being performed, so callers can use it to decide
    whether any fallback is needed at all.

    Game-type agnostic: prefix-relative (drive_c) paths get redirected when the
    prefix moved; everything else — native save dirs, RenPy customGames globs,
    off-prefix store roots — passes through untouched."""
    args = ["restore", "--api", "--preview"]
    if restore_root:
        args += ["--path", restore_root]
    if backup_id:
        args += ["--backup", backup_id]
    args += [title]
    data, _err = _run_ludusavi_json(args, timeout=120, tag=tag)
    plan = {"ok": False, "baked": [], "redirects": [], "targets": [],
            "changes": {}, "prefix_base": "", "n_files": 0,
            "title": title, "restore_root": restore_root, "backup_id": backup_id}
    if not data:
        return plan
    plan["ok"] = True

    baked: list[str] = []
    changes_by_baked: dict = {}
    for entry in (data.get("games") or {}).values():
        if not isinstance(entry, dict):
            continue
        for path, info in (entry.get("files") or {}).items():
            baked.append(path)
            changes_by_baked[path] = (
                str((info.get("change") if isinstance(info, dict) else "") or "").strip()
            )
    plan["baked"]   = baked
    plan["n_files"] = len(baked)

    current = _restore_prefix_base(game)
    plan["prefix_base"] = current or ""

    # Redirects only apply to prefix-relative paths. No current prefix (native,
    # or an unresolvable one) means nothing to retarget — leave paths alone.
    if current:
        # Compared resolved, so umu's pfx -> . symlink (".../X/pfx" vs
        # ".../X") isn't mistaken for a moved prefix while it exists.
        cur_norm = os.path.realpath(current)
        sources: set[str] = set()
        for path in baked:
            i = path.find("/drive_c/")
            if i != -1:
                sources.add(path[:i])
        for src in sorted(sources):
            if os.path.realpath(src) != cur_norm:
                plan["redirects"].append({"source": src, "target": current})

    plan["targets"] = [_map_restore_target(pth, plan["redirects"]) for pth in baked]
    plan["changes"] = {
        _map_restore_target(pth, plan["redirects"]): changes_by_baked.get(pth, "")
        for pth in baked
    }
    return plan


class LudusaviRestorePreviewWorker(_NAGOThread):
    """
    Probe what a restore of one title WOULD overwrite, before asking the user.

    Runs the same prefix-retarget resolution the real restore does (so the
    preview targets the prefix the restore will actually write to, not the one
    baked into the backup), then reads the per-file `change` tags out of
    `restore --api --preview`:

        "New"                 -> no file at the target yet (nothing clobbered)
        "Different" / "Same"  -> a file is already there (would be overwritten)

    Emits probed(n_overwrite, n_total). Anything inconclusive — no output, a
    ludusavi error, nothing resolved, an exception — emits (-1, -1), which
    callers treat as "unknown" and fall back to asking, so a failed probe can
    never silently skip a real warning.

    The game-level `change` field is deliberately NOT used: ludusavi reports a
    game as "Different" even when every file under it is "New" (verified on
    0.31.0), so only the per-file tags are counted.
    """
    # probed(n_overwrite, n_total, ctx). ctx carries the resolved plan so the
    # restore worker can reuse it instead of re-running an identical preview.
    probed = pyqtSignal(int, int, dict)

    def __init__(self, game: dict, title: str, restore_root: str = "",
                 backup_id: str = "", parent=None):
        super().__init__(parent)
        self._game         = dict(game)
        self._title        = title
        self._restore_root = restore_root
        self._backup_id    = backup_id

    def run(self):
        # Serialised: see _LUDUSAVI_LOCK.
        with _LUDUSAVI_LOCK:
            self._run_locked()

    def _run_locked(self):
        try:
            roots = ludusavi_roots_for_game(self._game)
            _write_ludusavi_config(roots, game=self._game)
            plan = _probe_restore_plan(
                self._game, self._title, self._restore_root, self._backup_id,
                tag="probe:redirect",
            )
            redirects = plan.get("redirects") or []
            if redirects:
                _write_ludusavi_config(roots, game=self._game, redirects=redirects)

            ctx = dict(plan)
            ctx["roots"] = roots

            if not plan.get("ok") or plan.get("n_files", 0) == 0:
                self.probed.emit(-1, -1, ctx)
                return

            # ── Which targets already exist? ──────────────────────────────────
            # Answered from the filesystem against the plan's redirect-mapped
            # targets — no second ludusavi call. This replaced a duplicate
            # `restore --preview` that was only there to read ludusavi's own
            # change tags. Both answers were computed side by side for a build
            # and agreed exactly across gog (14 targets, 0 existing), steam (43,
            # 0) and native/RenPy (13, 13 existing) — including which specific
            # files, not just the count. Existence is all the prompt needs;
            # ludusavi's Different-vs-Same split was always collapsed to
            # "exists" anyway.
            targets = plan.get("targets", []) or []
            n_total = len(targets)
            n_over  = 0
            for _path in targets:
                try:
                    _exists = os.path.exists(_path)
                except OSError:
                    # Unreadable path: treat as existing (conservative — the
                    # prompt appears rather than silently skipping a warning).
                    _exists = True
                if _exists:
                    n_over += 1
            if n_total == 0:
                self.probed.emit(-1, -1, ctx)
                return

            self.probed.emit(n_over, n_total, ctx)
        except Exception as e:
            _NAGOLog.session(f"[warn][ludusavi] restore overwrite probe failed: {e}")
            self.probed.emit(-1, -1, {})


class LudusaviRestoreWorker(_NAGOThread):
    """
    Restore one game's saves.

    Steps:
      1. Build the root list for this game type and write config.yaml.
      2. Run `restore --api --force <title>`.
      3. Parse the JSON response and emit done(summary) or failed(msg).

    Same alias-safe result parsing as LudusaviBackupWorker.
    """
    progress = pyqtSignal(str)
    done     = pyqtSignal(dict)
    failed   = pyqtSignal(str)

    def __init__(self, game: dict, title: str, restore_root: str = "",
                 backup_id: str = "", probe_ctx: dict | None = None, parent=None):
        super().__init__(parent)
        self._game  = dict(game)
        self._title        = title
        self._restore_root = restore_root
        # backup_id: a specific ludusavi version name (e.g. "backup-20260718T204648Z"
        # or the legacy ".") from the `backups` command, chosen in the version
        # picker. Empty = restore latest (ludusavi's default), preserving the
        # prior behavior for callers that don't pick a version.
        self._backup_id    = backup_id
        # probe_ctx: the plan LudusaviRestorePreviewWorker already resolved for
        # this exact restore. Reused only when it still describes this operation
        # (same title/root/backup AND the game's prefix hasn't moved since);
        # otherwise it's discarded and re-probed. Optional — callers that don't
        # pass one behave exactly as before.
        self._probe_ctx    = dict(probe_ctx) if probe_ctx else {}

    def _plan(self) -> dict:
        """The restore plan: reuse the probe's if it's still valid, else probe.

        Validity is strict — same title, same backup root, same backup id, and
        the same current prefix base. A prefix that moved between probe and
        write would make the cached redirect wrong, so that case re-probes."""
        ctx = self._probe_ctx
        if ctx and ctx.get("ok"):
            same = (
                ctx.get("title")        == self._title and
                ctx.get("restore_root") == self._restore_root and
                ctx.get("backup_id")    == self._backup_id and
                ctx.get("prefix_base")  == (_restore_prefix_base(self._game) or "")
            )
            if same:
                return ctx
        return _probe_restore_plan(
            self._game, self._title, self._restore_root, self._backup_id,
            tag="restore:plan",
        )

    def run(self):
        # Serialised: see _LUDUSAVI_LOCK.
        with _LUDUSAVI_LOCK:
            self._run_locked()

    def _run_locked(self):
        try:
            self.progress.emit("Preparing…")
            roots = ludusavi_roots_for_game(self._game)
            _write_ludusavi_config(roots, game=self._game)

            # ── Phase 1: does this restore resolve anything? ──────────────────
            # Asks about the RESTORE, not a backup. A `backup --preview` answers
            # "do saves exist in the live prefix right now", which is 0 whenever
            # you restore into a fresh prefix — i.e. the case restoring is FOR.
            # Reuses the overwrite probe's plan when it's still valid, so the
            # common path costs no extra subprocess at all.
            self.progress.emit("Checking saves…")
            secondary_manifest: Path | None = None
            plan       = self._plan()
            _redirects = plan.get("redirects") or []
            _n_targets = plan.get("n_files", 0)

            if _n_targets == 0:
                # ── Phase 2: fallback — inject .ludusavi.yaml into install dir ─
                # Only reached when the restore resolves NOTHING, so the folder
                # hint is the last thing left to try. Games whose restore
                # already resolves never come through here, which is why the
                # fallback stays available without costing every restore two
                # extra ludusavi calls.
                gt  = (self._game.get("game_type") or "").strip()
                exe = (self._game.get("exe_path") or "").strip()
                preview, _ = _run_ludusavi_json(
                    ["backup", "--api", "--preview", self._title], timeout=120,
                    tag="restore:phase1",
                )
                _n_phase1 = LudusaviBackupWorker._count_preview_files(preview)
                if _n_phase1 == 0 and exe and gt in ("gog", "proton"):
                    install_dir  = _find_install_dir(exe)
                    folder_name  = Path(install_dir).name if install_dir else ""
                    if install_dir and folder_name:
                        self.progress.emit("Retrying with folder hint…")
                        secondary_manifest = _write_secondary_manifest(
                            install_dir, self._title, folder_name
                        )
                        if secondary_manifest:
                            retry, _ = _run_ludusavi_json(
                                ["backup", "--api", "--preview", self._title], timeout=120,
                                tag="phase2-retry",
                            )
                            _n_retry = LudusaviBackupWorker._count_preview_files(retry)
                            if _n_retry == 0:
                                _remove_secondary_manifest(secondary_manifest)
                                secondary_manifest = None
                # The manifest may change what the restore resolves, so re-plan
                # before deciding on redirects.
                if secondary_manifest:
                    plan       = _probe_restore_plan(
                        self._game, self._title, self._restore_root, self._backup_id,
                        tag="restore:replan",
                    )
                    _redirects = plan.get("redirects") or []

            # ── Prefix retarget ────────────────────────────────────────────────
            # A backup bakes absolute save paths under the prefix it was made in.
            # If the game's prefix changed since (delete+reinstall → new @id),
            # those baked paths point at the old, now-gone prefix and a plain
            # restore writes into the void. The plan above already worked out
            # where the restore WOULD land; if that differs from the game's
            # current prefix, inject a ludusavi redirect (old→current). Same
            # prefix → no redirect, so the normal case is byte-for-byte
            # unchanged, and native/no-prefix games never produce one.
            try:
                if _redirects:
                    self.progress.emit("Retargeting prefix…")
                    _write_ludusavi_config(roots, game=self._game, redirects=_redirects)
                    for _rd in _redirects:
                        _NAGOLog.session(
                            f"[ludusavi][restore] redirect {_rd['source']} → {_rd['target']}"
                        )
            except Exception as _e:
                # Never block a restore on redirect resolution — worst case we
                # restore without it (old behavior).
                _NAGOLog.session(f"[warn][ludusavi] prefix redirect probe failed: {_e}")

            # ── Phase 3: real restore ──────────────────────────────────────────
            self.progress.emit("Restoring…")
            try:
                data, err = _run_ludusavi_json(
                    ["restore", "--api", "--force"]
                    + (["--path", self._restore_root] if self._restore_root else [])
                    + (["--backup", self._backup_id] if self._backup_id else [])
                    + [self._title], timeout=600, tag="restore:WRITE",
                )
            finally:
                _remove_secondary_manifest(secondary_manifest)

            if not data:
                self.failed.emit(err or "Restore produced no output.")
                return
            overall = data.get("overall", {}) or {}
            games   = data.get("games",   {}) or {}
            total_files = sum(
                len((entry.get("files") or {}))
                for entry in games.values()
                if isinstance(entry, dict)
            )
            summary = {
                "processedGames": overall.get("processedGames", 0),
                "totalBytes":     overall.get("totalBytes", 0),
                "fileCount":      total_files,
                "anyFailed":      bool((data.get("errors") or {}).get("someGamesFailed", False)),
            }
            for _gname, _entry in (games or {}).items():
                if not isinstance(_entry, dict):
                    continue
            self.done.emit(summary)
        except Exception as e:
            self.failed.emit(str(e))


class LudusaviBackupsListWorker(_NAGOThread):
    """
    List the versioned backups ludusavi holds for one title in one backup root.

    Runs `backups --api --path <root> <title>` and emits the per-version list
    (newest first). Each version dict: {"name": str, "when": datetime|None,
    "locked": bool}. `name` is the ID passed to `restore --backup`; the legacy
    single backup reports name ".". Fast (folder-metadata read only) but still
    a subprocess, so it runs off the UI thread like every other ludusavi call.
    """
    listed = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, title: str, root: str = "", parent=None):
        super().__init__(parent)
        self._title = title
        self._root  = root

    def run(self):
        try:
            args = ["backups", "--api"]
            if self._root:
                args += ["--path", self._root]
            args += [self._title]
            data, err = _run_ludusavi_json(args, timeout=120, tag="versions:list")
            if not data:
                self.failed.emit(err or "No backup list produced.")
                return
            games = (data.get("games") or {}) if isinstance(data, dict) else {}
            # Match the title alias-safely: prefer exact key, else the sole entry.
            entry = games.get(self._title)
            if entry is None and len(games) == 1:
                entry = next(iter(games.values()))
            raw = (entry.get("backups") or []) if isinstance(entry, dict) else []

            from datetime import datetime as _datetime
            versions = []
            for b in raw:
                if not isinstance(b, dict):
                    continue
                name = str(b.get("name") or "").strip()
                if not name:
                    continue
                when = None
                w = str(b.get("when") or "").strip()
                if w:
                    try:
                        when = _datetime.fromisoformat(w).astimezone()
                    except Exception:
                        when = None
                versions.append({
                    "name":   name,
                    "when":   when,
                    "locked": bool(b.get("locked", False)),
                })
            # Newest first; entries without a timestamp sink to the bottom.
            versions.sort(
                key=lambda v: v["when"].timestamp() if v["when"] else 0.0,
                reverse=True,
            )
            self.listed.emit(versions)
        except Exception as e:
            self.failed.emit(str(e))


class LudusaviVersionSizeWorker(_NAGOThread):
    """
    Compute file-count + total bytes for each backup version, progressively.

    For every version name, runs `restore --api --preview --backup <name>
    [--path <root>] <title>` and emits sized(name, file_count, total_bytes)
    as each completes, then all_done(). `backups` itself reports no size, so a
    per-version restore --preview is the only tool-owned source (we deliberately
    do NOT du the on-disk folders — that couples to ludusavi's internal layout).
    One preview subprocess per version: cheap at the 1-5 versions seen in
    practice, bounded by the --full-limit cap nobody hits. A version whose
    preview fails emits (name, -1, -1) so the row can show "size unavailable"
    instead of hanging.
    """
    sized    = pyqtSignal(str, int, int)
    all_done = pyqtSignal()

    def __init__(self, title: str, root: str, names: list, parent=None):
        super().__init__(parent)
        self._title = title
        self._root  = root
        self._names = list(names)

    def run(self):
        for name in self._names:
            if self.isInterruptionRequested():
                break
            try:
                args = ["restore", "--api", "--preview", "--backup", name]
                if self._root:
                    args += ["--path", self._root]
                args += [self._title]
                data, _ = _run_ludusavi_json(args, timeout=120)
                if not data:
                    self.sized.emit(name, -1, -1)
                    continue
                overall = (data.get("overall") or {}) if isinstance(data, dict) else {}
                games   = (data.get("games")   or {}) if isinstance(data, dict) else {}
                count = sum(
                    len((g.get("files") or {}))
                    for g in games.values()
                    if isinstance(g, dict)
                )
                total = int(overall.get("totalBytes", 0) or 0)
                self.sized.emit(name, count, total)
            except Exception:
                self.sized.emit(name, -1, -1)
        self.all_done.emit()


class RestoreVersionPickerDialog(_NAGODialog):
    """
    "Show backups": every ludusavi backup of one game, newest first — from the
    manual and the auto folder in one list (tagged when both exist). Restore
    the selected one (button or left double-click), move one to the Trash
    (Delete — the differentials built on it go with it), or every backup of
    the game (Delete all). Always shown, even for a single backup, so it can
    be used just to look. File count and size fill in per row as
    LudusaviVersionSizeWorker returns them.

    versions: dicts with name / when / locked / root. root_labels: root →
    "Manual" / "Auto". After exec: chosen() is (root, backup id) when
    accepted; deleted_any says whether anything went to the Trash.
    """

    def __init__(self, parent, game_name: str, title: str, versions: list,
                 overwrite_count: int = -1, root_labels: "dict | None" = None):
        super().__init__(parent)
        self._overwrite_count = int(overwrite_count)
        self._game_name = game_name
        self._title = title
        self._versions = list(versions)
        self._labels = dict(root_labels or {})
        self._tagged = len({v.get("root", "") for v in self._versions}) > 1
        self._size_workers = []
        self.deleted_any = False

        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        _min_w = 560 + self._SHADOW * 2
        _min_h = 300 + self._SHADOW * 2
        self.setMinimumSize(_min_w, _min_h)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root_frame = QFrame()
        root_frame.setObjectName("dialogRoot")
        outer.addWidget(root_frame)

        lay = QVBoxLayout(root_frame)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(10)

        title_lbl = QLabel(f"Backups of {game_name}")
        title_lbl.setObjectName("dlgTitle")
        title_lbl.setWordWrap(True)
        lay.addWidget(title_lbl)

        if self._overwrite_count > 0:
            _sub_txt = (f"Restoring one replaces {self._overwrite_count} existing "
                        f"save file(s).")
        elif self._overwrite_count == 0:
            _sub_txt = "No save files exist yet, so restoring overwrites nothing."
        else:
            _sub_txt = "Restoring one overwrites the current save files."
        sub = QLabel(_sub_txt + " Deleted backups go to the Trash.")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        self._list = LeftDoubleClickList()
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 QSizePolicy.Policy.Expanding)
        self._fill()
        self._list.itemDoubleClicked.connect(lambda *_: self.accept())
        lay.addWidget(self._list)

        lay.addSpacing(6)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._del_btn = QPushButton("  Delete")
        self._del_btn.setObjectName("secondary")
        self._del_btn.setIcon(ph_icon("trash", 18))
        self._del_btn.setToolTip(tips.BK_DELETE)
        self._del_btn.clicked.connect(self._on_delete)
        self._del_all_btn = QPushButton("  Delete all")
        self._del_all_btn.setObjectName("secondary")
        self._del_all_btn.setIcon(ph_icon("trash", 18))
        self._del_all_btn.setToolTip(tips.BK_DELETE_ALL)
        self._del_all_btn.clicked.connect(self._on_delete_all)
        btn_close = QPushButton("  Close")
        btn_close.setObjectName("secondary")
        btn_close.setIcon(ph_icon("x", 22))
        self._restore_btn = QPushButton("  Restore")
        self._restore_btn.setObjectName("primary")
        self._restore_btn.setIcon(ph_icon("arrows-counter-clockwise", 18, "#ffffff"))
        btn_close.clicked.connect(self.reject)
        self._restore_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._del_btn)
        btn_row.addWidget(self._del_all_btn)
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        btn_row.addWidget(self._restore_btn)
        lay.addLayout(btn_row)

        # One fixed default size, then whatever you last resized it to
        # (config "restore_picker_size"). It used to size itself from the
        # number of versions, so it opened at a different height every time
        # and never kept a size you chose.
        row_h = self._list.sizeHintForRow(0)
        if row_h <= 0:
            row_h = 28
        self._list.setMinimumHeight(2 * row_h + 10)
        _w, _h = 620 + self._SHADOW * 2, 190 + self._SHADOW * 2 + 8 * row_h
        try:
            _saved = load_config().get("restore_picker_size") or []
            if len(_saved) == 2:
                _w, _h = max(_min_w, int(_saved[0])), max(_min_h, int(_saved[1]))
        except Exception:
            pass
        self.resize(_w, _h)

        # Bottom-right resize handle. Same primitive as ManualPathsDialog; on
        # Wayland (Qt6) QSizeGrip routes through startSystemResize.
        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)

        self._start_sizing()

    # ── rows ──
    def _fill(self):
        self._list.clear()
        self._row_base = {}
        for v in self._versions:
            tag = (f"{self._labels.get(v.get('root', ''), '')}   ·   "
                   if self._tagged else "")
            base = tag + self._base_text(v)
            it = QListWidgetItem(f"{base}      …")
            it.setData(Qt.ItemDataRole.UserRole, (v.get("root", ""), v["name"]))
            self._list.addItem(it)
            self._row_base[(v.get("root", ""), v["name"])] = base
        if self._list.count():
            self._list.setCurrentRow(0)

    def _row_of(self, key) -> "QListWidgetItem | None":
        for i in range(self._list.count()):
            it = self._list.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == key:
                return it
        return None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Park the grip at the dialogRoot's inner bottom-right corner, just
        # inside the shadow margin.
        if hasattr(self, "_grip"):
            s = self._SHADOW
            self._grip.move(self.width()  - s - self._grip.width(),
                            self.height() - s - self._grip.height())
            self._grip.raise_()

    @staticmethod
    def _base_text(v: dict) -> str:
        when = v.get("when")
        if when is not None:
            date_str = when.strftime("%b %d, %Y · %H:%M")
            age      = RestoreVersionPickerDialog._age_str(when)
            head     = f"{date_str}   ({age})"
        else:
            head = "unknown date"
        if v.get("locked"):
            head += "   ·   locked"
        return head

    @staticmethod
    def _age_str(when) -> str:
        from datetime import datetime as _dt
        try:
            now  = _dt.now(when.tzinfo)
            secs = (now - when).total_seconds()
        except Exception:
            return "?"
        if secs < 0:
            return "just now"
        mins = secs / 60
        if mins < 1:
            return "just now"
        if mins < 60:
            return f"{int(mins)} min ago"
        hrs = mins / 60
        if hrs < 24:
            return f"{int(hrs)} h ago"
        days = hrs / 24
        if days < 30:
            return f"{int(days)} d ago"
        return when.strftime("%b %d, %Y")

    # ── sizes, one worker per backup folder ──
    def _start_sizing(self):
        by_root: dict = {}
        for v in self._versions:
            by_root.setdefault(v.get("root", ""), []).append(v["name"])
        for root, names in by_root.items():
            w = LudusaviVersionSizeWorker(self._title, root, names)
            w.sized.connect(lambda n, c, b, r=root: self._on_sized(r, n, c, b))
            w.finished.connect(w.deleteLater)
            self._size_workers.append(w)
            w.start()

    def _on_sized(self, root: str, name: str, count: int, total_bytes: int):
        it = self._row_of((root, name))
        if it is None:
            return
        base = self._row_base.get((root, name), "")
        if count < 0 or total_bytes < 0:
            tail = "size unavailable"
        else:
            mb = total_bytes / (1024 * 1024)
            tail = f"{count} file(s) · {mb:.1f} MB"
        it.setText(f"{base}      {tail}")

    # ── delete ──
    def _selected(self):
        it = self._list.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it is not None else None

    def _on_delete(self):
        key = self._selected()
        if not key:
            return
        root, name = key
        plan = backup_delete_plan(root, self._title, name)
        if plan.get("error"):
            NAGOMessageBox.warning(self, "Delete Backup", plan["error"])
            return
        it = self._list.currentItem()
        what = self._row_base.get(key, name)
        extra = len(plan["names"]) - 1
        msg = f"Move this backup to the Trash?\n\n{what}"
        if extra:
            msg += (f"\n\n{extra} later backup(s) only store changes on top of it, "
                    f"so they go to the Trash with it.")
        if plan.get("only"):
            msg += "\n\nIt's the last one in this folder, so the whole folder goes."
        if NAGOMessageBox.question(self, "Delete Backup", msg) != QMessageBox.StandardButton.Yes:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            err = delete_backup_version(root, self._title, name)
        finally:
            QApplication.restoreOverrideCursor()
        if err:
            NAGOMessageBox.warning(self, "Delete Backup", err)
            return
        self.deleted_any = True
        gone = set(plan["names"])
        self._versions = [v for v in self._versions
                          if not (v.get("root", "") == root and v["name"] in gone)]
        row = self._list.row(it) if it is not None else 0
        for n in gone:
            r = self._row_of((root, n))
            if r is not None:
                self._list.takeItem(self._list.row(r))
        if not self._list.count():
            self.reject()
            return
        self._list.setCurrentRow(min(row, self._list.count() - 1))

    def _on_delete_all(self):
        folders = [f for f in (ludusavi_backup_folder(r, self._title)
                               for r in sorted({v.get("root", "") for v in self._versions}))
                   if f is not None]
        if not folders:
            return
        n = len(self._versions)
        where = " and ".join(self._labels.get(str(f.parent), "") or str(f.parent)
                             for f in folders) if self._tagged else ""
        msg = (f"Move all {n} backup(s) of {self._game_name} to the Trash?"
               + (f"\n\nFrom both folders: {where}." if where else ""))
        if NAGOMessageBox.question(self, "Delete All Backups", msg) != QMessageBox.StandardButton.Yes:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            err = delete_all_backups(folders)
        finally:
            QApplication.restoreOverrideCursor()
        if err:
            NAGOMessageBox.warning(self, "Delete All Backups", err)
        self.deleted_any = True
        self.reject()

    def chosen(self) -> tuple:
        """(root, backup id) of the selected row, or ('', '')."""
        return self._selected() or ("", "")

    def chosen_backup_id(self) -> str:
        return self.chosen()[1]

    def _keep_size(self):
        try:
            merge_save_config({"restore_picker_size": [self.width(), self.height()]})
        except Exception:
            pass

    def reject(self):
        self._stop_worker()
        self._keep_size()
        super().reject()

    def accept(self):
        if not self._selected():
            return
        self._stop_worker()
        self._keep_size()
        super().accept()

    def _stop_worker(self):
        ws, self._size_workers = self._size_workers, []
        for w in ws:
            try:
                # Ask it to stop after the preview in flight, then detach. It
                # used to be waited on for up to 3 s on the UI thread — a
                # visible freeze on Restore/Cancel while a preview was running.
                w.requestInterruption()
                w.stop_safely(150)
            except Exception:
                pass


# ── Deleting ludusavi backups (to the Trash) ────────────────────────────────
# Ludusavi has no delete command. Its own retention does it by dropping the
# backup's entry from the game folder's mapping.yaml; the next backup then
# removes any backup-* folder the index no longer names. NAGO does the same,
# but moves the files to the Trash instead (restorable). mapping.yaml is the
# block YAML ludusavi writes: each full backup a "  - name:" item under
# "backups:", its differentials "      - name:" items under "    children:".
# Anything that doesn't look like that is refused, never guessed at; after the
# edit ludusavi itself must read the index back, or the edit is undone.
import re as _re

_MAP_ITEM_RE = _re.compile(r"^( *)- name: *(.*?)\s*$")


def ludusavi_backup_folder(root: str, title: str) -> "Path | None":
    """<root>/<title folder> when it holds a ludusavi index, else None."""
    if not (root and title):
        return None
    p = Path(root) / _ludusavi_sanitize_title(title)
    return p if (p / "mapping.yaml").is_file() else None


def _trash_only(path) -> str:
    """Move to the desktop Trash with gio. '' on success, else why not — never
    falls back to a hard delete (unlike _trash_or_delete_path)."""
    gio = shutil.which("gio")
    if not gio:
        return "gio isn't installed, so NAGO can't move files to the Trash"
    try:
        r = subprocess.run([gio, "trash", str(path)], capture_output=True,
                           text=True, timeout=60)
    except Exception as e:
        return str(e)
    return "" if r.returncode == 0 else (r.stderr.strip() or f"gio exit {r.returncode}")


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def _mapping_entries(lines: list) -> "list | None":
    """The backups in a mapping.yaml, as dicts: name, kind ('full'/'diff'),
    start/end line (end exclusive), locked, parent (full's index for a diff),
    children (diff indexes for a full). None when the layout isn't the one
    ludusavi writes."""
    try:
        b0 = next(i for i, l in enumerate(lines) if l.rstrip() == "backups:")
    except StopIteration:
        return None
    entries, cur_full = [], None
    i = b0 + 1
    while i < len(lines):
        l = lines[i]
        if l.strip() and not l.startswith(" "):
            break                                   # next top-level key
        m = _MAP_ITEM_RE.match(l)
        if m and len(m.group(1)) in (2, 6):
            ind = len(m.group(1))
            if ind == 6 and cur_full is None:
                return None
            j = i + 1
            while j < len(lines) and (not lines[j].strip()
                                      or len(lines[j]) - len(lines[j].lstrip(" ")) > ind):
                j += 1                              # a full's block includes its children
            e = {"name": _unquote(m.group(2)), "kind": "full" if ind == 2 else "diff",
                 "start": i, "end": j, "locked": False, "parent": None, "children": []}
            # Own "locked: true" only — at the entry's own key indent.
            key_ind = " " * (ind + 2)
            for k in range(i + 1, j):
                if lines[k].startswith(key_ind + "children:"):
                    break
                if lines[k].rstrip() == key_ind + "locked: true":
                    e["locked"] = True
            if ind == 2:
                cur_full = len(entries)
            else:
                e["parent"] = cur_full
                entries[cur_full]["children"].append(len(entries))
            entries.append(e)
            i = i + 1 if ind == 2 else j
            continue
        i += 1
    return entries if entries else None


def backup_delete_plan(root: str, title: str, name: str) -> dict:
    """What deleting one backup takes: {'error'} or {'names': [the backup and
    the differentials built on it], 'only': True when nothing would be left
    in this folder}. Locked backups (or a full one with a locked
    differential) are refused, like ludusavi's own retention does."""
    folder = ludusavi_backup_folder(root, title)
    if folder is None:
        return {"error": "This backup's folder wasn't found."}
    try:
        lines = (folder / "mapping.yaml").read_text(encoding="utf-8").splitlines()
    except OSError as e:
        return {"error": f"Couldn't read the backup index: {e}"}
    entries = _mapping_entries(lines)
    if entries is None:
        return {"error": "The backup index isn't in a layout NAGO knows, so it "
                         "won't edit it. Use Delete all, or ludusavi itself."}
    idx = next((k for k, e in enumerate(entries) if e["name"] == name), None)
    if idx is None:
        return {"error": f"Backup {name} isn't in the index."}
    e = entries[idx]
    names = [name] + [entries[c]["name"] for c in e["children"]]
    if e["locked"] or any(entries[c]["locked"] for c in e["children"]):
        return {"error": "This backup is locked in ludusavi (or one built on it "
                         "is), so it isn't deleted. Unlock it in ludusavi first."}
    return {"names": names, "only": len(names) == len(entries), "folder": folder}


def delete_backup_version(root: str, title: str, name: str) -> str:
    """Move one backup (and the differentials built on it) to the Trash and
    drop it from mapping.yaml. A copy of the index goes to the Trash too.
    '' on success, else the reason; nothing is changed on failure."""
    plan = backup_delete_plan(root, title, name)
    if plan.get("error"):
        return plan["error"]
    if plan["only"]:
        return delete_all_backups([plan["folder"]])
    folder: Path = plan["folder"]
    mp = folder / "mapping.yaml"
    original = mp.read_text(encoding="utf-8")
    lines = original.splitlines()
    entries = _mapping_entries(lines)
    idx = next(k for k, e in enumerate(entries) if e["name"] == name)
    e = entries[idx]
    drop = set(range(e["start"], e["end"]))
    new = [l for k, l in enumerate(lines) if k not in drop]
    if e["kind"] == "diff":
        par = entries[e["parent"]]
        if len(par["children"]) == 1:              # its last differential
            for k in range(par["start"], par["end"]):
                if lines[k].rstrip() == "    children:":
                    pos = k - sum(1 for d in drop if d < k)
                    new[pos] = "    children: []"
                    break
    files = []
    for n in plan["names"]:
        if n == ".":
            # The first, legacy-style backup lives loose in the game folder.
            files += [p for p in folder.iterdir()
                      if p.name.startswith("drive-") or p.name.startswith("registry.")]
        else:
            p = folder / n
            if p.exists():
                files.append(p)
    keep = folder / f"mapping (before deleting {name}).yaml"
    try:
        keep.write_text(original, encoding="utf-8")
        mp.write_text("\n".join(new) + "\n", encoding="utf-8")
    except OSError as e:
        try:
            mp.write_text(original, encoding="utf-8")
            keep.unlink(missing_ok=True)
        except OSError:
            pass
        return f"Couldn't update the backup index: {e}"

    def _undo(msg):
        try:
            mp.write_text(original, encoding="utf-8")
            keep.unlink(missing_ok=True)
        except OSError:
            pass
        return msg

    # Ludusavi must still read the index, and without this backup.
    data, err = _run_ludusavi_json(["backups", "--api", "--path", str(root), title],
                                   timeout=60, tag="versions:verify")
    games = (data.get("games") or {}) if isinstance(data, dict) else {}
    ent = games.get(title) or (next(iter(games.values())) if len(games) == 1 else None)
    left = {str(b.get("name")) for b in ((ent or {}).get("backups") or []) if isinstance(b, dict)}
    if not left or set(plan["names"]) & left:
        return _undo("Ludusavi didn't accept the edited backup index, so nothing "
                     "was deleted." + (f" ({err})" if err else ""))
    for k, p in enumerate(files):
        why = _trash_only(p)
        if why and k == 0:
            return _undo(f"Couldn't move {p.name} to the Trash: {why}. Nothing was deleted.")
        if why:
            # Part of it is already in the Trash: keep the index edited (the
            # backup is gone either way); ludusavi removes the leftover
            # backup-* folder on its next backup.
            return (f"Couldn't move {p.name} to the Trash: {why}. The backup is "
                    f"removed from the list; that leftover folder isn't.")
    _trash_only(keep)
    _NAGOLog.session(f"[backups] '{title}': moved {', '.join(plan['names'])} to the Trash ({root})")
    return ""


def delete_all_backups(folders: list) -> str:
    """Move whole ludusavi game folders (index included) to the Trash.
    '' on success, else the reason."""
    for f in folders:
        why = _trash_only(f)
        if why:
            return f"Couldn't move {f} to the Trash: {why}"
        _NAGOLog.session(f"[backups] moved {f} to the Trash")
    return ""


class ManualBackupWorker(_NAGOThread):
    """Raw-copy fallback backup when ludusavi finds nothing.
    Copies each stored path (file or directory) into
    NAGO_MANUAL_BACKUPS/<sanitized_title>/, replacing the destination."""
    done   = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, game: dict, paths: list):
        super().__init__()
        self._game  = game
        self._paths = paths

    def run(self):
        import datetime as _dt
        title   = (self._game.get("name") or "game").strip()
        safe    = _ludusavi_sanitize_title(title)
        dest    = NAGO_MANUAL_BACKUPS / safe
        staging = NAGO_MANUAL_BACKUPS / (safe + ".staging")
        old     = NAGO_MANUAL_BACKUPS / (safe + ".old")
        # Each path is stored under its last component, so two entries with the
        # same one (…/Game/saves and …/Profile/saves) used to be merged into a
        # single folder — and a restore then wrote that mix back to both.
        _names = [Path(p).name for p in self._paths]
        _dupes = sorted({n for n in _names if _names.count(n) > 1})
        if _dupes:
            self.failed.emit(
                "Two save paths end in the same name ("
                + ", ".join(f'"{d}"' for d in _dupes)
                + ") and would overwrite each other in the backup.\n\n"
                "Open Save Paths and remove one, or pick their parent folder."
            )
            return
        try:
            # Copy into a staging folder first. The existing backup is NOT
            # touched until we've confirmed there's something to replace it with,
            # so backing up a game with no save files can never wipe a good backup.
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True, exist_ok=True)
            copied_files = 0
            copied_bytes = 0
            for p in self._paths:
                src_path = Path(p)
                if not src_path.exists():
                    _NAGOLog.session(f"[manual-backup] skip missing: {p}")
                    continue
                if src_path.is_dir():
                    dst = staging / src_path.name
                    shutil.copytree(str(src_path), str(dst), dirs_exist_ok=True)
                    for f in dst.rglob("*"):
                        if f.is_file():
                            copied_files += 1
                            copied_bytes += f.stat().st_size
                else:
                    shutil.copy2(str(src_path), str(staging / src_path.name))
                    copied_files += 1
                    copied_bytes += src_path.stat().st_size

            if copied_files == 0:
                # Nothing to back up — discard staging, leave the old backup as-is.
                shutil.rmtree(staging, ignore_errors=True)
                _NAGOLog.session(
                    f"[manual-backup] no files found for '{title}' — "
                    f"existing backup left untouched"
                )
                self.failed.emit(
                    "No save files were found to back up.\n\n"
                    "Your existing backup was left untouched."
                )
                return

            # Swap staging into place: move the current backup aside, move
            # staging in, then drop the old one. Renames are within one folder
            # (same filesystem), so each step is atomic.
            if dest.exists():
                if old.exists():
                    shutil.rmtree(old, ignore_errors=True)
                dest.rename(old)
            staging.rename(dest)
            if old.exists():
                shutil.rmtree(old, ignore_errors=True)

            self.done.emit({
                "fileCount":  copied_files,
                "totalBytes": copied_bytes,
                "dest":       str(dest),
                "stamp":      _fmt_stamp_short(_dt.datetime.now()),
            })
        except Exception as e:
            # If we'd already moved the old backup aside, put it back so a
            # failed swap never leaves the user with no backup.
            try:
                if not dest.exists() and old.exists():
                    old.rename(dest)
            except Exception:
                pass
            shutil.rmtree(staging, ignore_errors=True)
            self.failed.emit(str(e))


class ManualRestoreWorker(_NAGOThread):
    """Reverse of ManualBackupWorker — copies backed-up files from
    NAGO_MANUAL_BACKUPS/<title>/<basename> back to their original locations
    stored in custom_save_paths. Overwrites live files (caller has confirmed)."""
    done   = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, game: dict, paths: list):
        super().__init__()
        self._game  = game
        self._paths = paths

    def run(self):
        title = (self._game.get("name") or "game").strip()
        safe  = _ludusavi_sanitize_title(title)
        src_root = NAGO_MANUAL_BACKUPS / safe
        if not src_root.is_dir():
            self.failed.emit("No manual backup found on disk.")
            return
        try:
            restored = 0
            for orig in self._paths:
                orig_path = Path(orig)
                basename  = orig_path.name
                backup_item = src_root / basename
                if not backup_item.exists():
                    _NAGOLog.session(f"[manual-restore] backup missing for: {basename}")
                    continue
                if backup_item.is_dir():
                    # Restore directory contents back into the original location
                    orig_path.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(str(backup_item), str(orig_path), dirs_exist_ok=True)
                    restored += sum(1 for f in backup_item.rglob("*") if f.is_file())
                else:
                    orig_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(backup_item), str(orig_path))
                    restored += 1
            self.done.emit({"restored": restored})
        except Exception as e:
            self.failed.emit(str(e))


# ── Save locations list (Save backups tab) ────────────────────────────────────
# Where this game's saves are: Ludusavi's own backup preview (exactly what Back
# up would grab) or the manual paths. One row per folder, files underneath.
# Cached per game across dialog opens; the key folds in everything that can
# change the answer, so playing the game, a backup or new paths rescan on their
# own — no timer, no watcher.
_SAVE_LIST_CACHE: dict = {}       # game id -> (key, rows)
_SAVE_LIST_CHILD_CAP = 200        # files listed under one folder before "… N more"


def _save_size(n: int) -> str:
    """_human_size, but a file under 1 KB reads "120 B" rather than "0 KB"."""
    return f"{int(n)} B" if int(n) < 1024 else _human_size(int(n))


def _save_list_group(files) -> list:
    """[(path, bytes)] -> one row per folder holding them."""
    groups: dict = {}
    for path, size in files:
        d, name = os.path.split(str(path))
        g = groups.setdefault(d, {"dir": d, "kind": "dir", "files": [], "count": 0, "size": 0})
        g["count"] += 1
        g["size"] += int(size or 0)
        g["files"].append((name, int(size or 0)))
    rows = sorted(groups.values(), key=lambda g: g["dir"].lower())
    for g in rows:
        g["files"].sort(key=lambda f: f[0].lower())
    return rows


def _save_list_scan_manual(paths) -> list:
    """The paths picked under Save paths: a folder lists every file inside it
    (what the copy backup takes), a file stands alone, a gone path says so."""
    rows = []
    for raw in paths:
        p = Path(str(raw)).expanduser()
        if p.is_dir():
            files = []
            for root, _dirs, names in os.walk(p):
                for n in names:
                    fp = os.path.join(root, n)
                    try:
                        sz = os.path.getsize(fp)
                    except OSError:
                        sz = 0
                    files.append((os.path.relpath(fp, p), sz))
            files.sort(key=lambda f: f[0].lower())
            rows.append({"dir": str(p), "kind": "dir", "files": files,
                         "count": len(files), "size": sum(sz for _n, sz in files)})
        elif p.is_file():
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            rows.append({"dir": str(p), "kind": "file", "files": [], "count": 1, "size": sz})
        else:
            rows.append({"dir": str(p), "kind": "missing", "files": [], "count": 0, "size": 0})
    return rows


def _save_path_display(path: str, install_dir: str = "") -> str:
    """Short form for the list: inside a Wine prefix → "Prefix › Documents/…"
    (the drive_c/users/<name>/ part dropped), inside the game folder →
    "Game folder › …", under home → "~/…". Full path stays in the menu."""
    s = str(path)
    if install_dir:
        base = str(install_dir).rstrip("/")
        if s == base:
            return "Game folder"
        if s.startswith(base + "/"):
            return "Game folder › " + s[len(base) + 1:]
    i = s.find("/drive_c/")
    if i != -1:
        rel = s[i + len("/drive_c/"):]
        if rel.startswith("users/"):
            parts = rel.split("/", 2)
            rel = parts[2] if len(parts) > 2 else ""
        return "Prefix › " + rel if rel else "Prefix"
    return _home_short(s)


class SaveListWorker(_NAGOThread):
    """Builds the save locations list off the UI thread. Manual: walks the
    picked paths. Ludusavi: `backup --api --preview` per title, set up the
    same way LudusaviBackupWorker sets up the real backup (roots, config,
    secondary manifest), so the list is what a backup would take."""
    done   = pyqtSignal(object)    # list of rows (see _save_list_group)
    failed = pyqtSignal(str)

    def __init__(self, game: dict, titles=None, manual=None, parent=None):
        super().__init__(parent)
        self._game = dict(game)
        self._titles = list(titles or [])
        self._manual = manual

    def run(self):
        try:
            if self._manual is not None:
                self.done.emit(_save_list_scan_manual(self._manual))
                return
            with _LUDUSAVI_LOCK:
                rows = self._preview()
            self.done.emit(rows)
        except Exception as e:
            _NAGOLog.session(f"[savelist] {e}")
            self.failed.emit(str(e))

    def _preview(self) -> list:
        roots = ludusavi_roots_for_game(self._game)
        _write_ludusavi_config(roots, game=self._game)
        gt = (self._game.get("game_type") or "").strip()
        exe = (self._game.get("exe_path") or "").strip()
        install_dir = _find_install_dir(exe) if exe and gt in ("gog", "proton") else ""
        files: dict = {}
        for title in self._titles:
            sec = None
            if install_dir and Path(install_dir).name:
                sec = _write_secondary_manifest(install_dir, title, Path(install_dir).name)
            try:
                data, _err = _run_ludusavi_json(["backup", "--api", "--preview", title],
                                                timeout=120, tag="savelist")
            finally:
                _remove_secondary_manifest(sec)
            for entry in ((data or {}).get("games") or {}).values() if isinstance(data, dict) else ():
                if not isinstance(entry, dict):
                    continue
                for path, info in (entry.get("files") or {}).items():
                    info = info if isinstance(info, dict) else {}
                    if info.get("ignored"):
                        continue
                    files[path] = int(info.get("bytes", info.get("size", 0)) or 0)
        return _save_list_group(files.items())


class _SaveListDelegate(QStyledItemDelegate):
    """Paints the save list: caret + short path on folder rows, file names
    indented under them, muted sizes on the right, faint grid lines between
    rows and before the size column."""
    # 28: the Edit Game backups tab gives the list 170 px, which at 30 px a
    # row held 5 rows and left 18 px blank; 28 fits exactly 6.
    ROW_H = 28

    def __init__(self, view):
        super().__init__(view)
        self._view = view

    def sizeHint(self, opt, idx):
        return QSize(opt.rect.width(), self.ROW_H)

    def paint(self, p, opt, idx):
        p.save()
        r = opt.rect
        data = idx.data(Qt.ItemDataRole.UserRole) or {}
        child = idx.parent().isValid()
        if opt.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(r, QColor(_t("#26262c", "#f4f4f5")))
        line = QPen(QColor(_t("#2c2c33", "#e4e4e7")))
        line.setCosmetic(True)          # one screen pixel at any scale (see _HairLine)
        line.setWidth(0)
        p.setPen(line)
        p.drawLine(r.left(), r.bottom(), r.right(), r.bottom())
        f = QFont(opt.font)
        f.setPixelSize(13)
        p.setFont(f)
        fm = QFontMetrics(f)
        # File names and sizes: a step under the folder rows' text, but not
        # faded (#7a7a84 read as disabled on the dark card).
        muted = QColor(_t("#a1a1aa", "#52525b"))
        if idx.column() == 1:
            p.drawLine(r.left(), r.top(), r.left(), r.bottom())
            p.setPen(muted)
            p.drawText(r.adjusted(10, 0, -10, 0),
                       int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                       idx.data(Qt.ItemDataRole.DisplayRole) or "")
            p.restore()
            return
        x = r.left() + 10
        if not child and data.get("kind") == "dir" and data.get("count"):
            name = "caret-down" if self._view.isExpanded(idx) else "caret-right"
            ph_icon(name, 12, muted.name()).paint(p, QRect(x, r.center().y() - 6, 12, 12))
        x = r.left() + (44 if child else 30)
        if child or data.get("kind") in ("missing", "more"):
            p.setPen(muted)
        else:
            p.setPen(QColor(_t("#e4e4e7", "#27272a")))
        text = idx.data(Qt.ItemDataRole.DisplayRole) or ""
        room = max(0, r.right() - 8 - x)
        p.drawText(QRect(x, r.top(), room, r.height()),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   fm.elidedText(text, Qt.TextElideMode.ElideMiddle, room))
        p.restore()


class _WholeRowsBox(QWidget):
    """Holds the save list at a height of whole rows: the room it's given,
    rounded down to a multiple of the row height (plus the list's 1 px
    border), top-aligned — so the last row is never cut in half."""
    def __init__(self, view, row_h: int, parent=None):
        super().__init__(parent)
        self._view = view
        self._row_h = row_h
        view.setParent(self)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def sizeHint(self):
        return self._view.sizeHint()

    def minimumSizeHint(self):
        return QSize(0, self._row_h + 2 * self._view.frameWidth())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        frame = 2 * self._view.frameWidth()
        rows = max(1, (self.height() - frame) // self._row_h)
        self._view.setGeometry(0, 0, self.width(), rows * self._row_h + frame)


class SaveListView(QTreeWidget):
    """The list itself. Left click opens/closes a folder; right click gives
    Open folder / Copy path / Refresh, in NAGO's menu style."""
    refresh_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("saveList")
        self.setColumnCount(2)
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setIndentation(0)
        self.setUniformRowHeights(True)
        self.setExpandsOnDoubleClick(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setItemDelegate(_SaveListDelegate(self))
        # Scrolls a whole row at a time, so the top row is never cut.
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.itemClicked.connect(self._toggle)
        self.restyle()

    def restyle(self):
        self.setStyleSheet(
            f"QTreeWidget#saveList {{ background: transparent; border: 1px solid "
            f"{_t('#2c2c33', '#e4e4e7')}; border-radius: 8px; }}"
            "QTreeWidget#saveList::item { border: none; background: transparent; }")

    def set_rows(self, rows: list, install_dir: str = ""):
        self.clear()
        widest = 0
        fm = QFontMetrics(self.font())
        for g in rows:
            if g["kind"] == "missing":
                size = "Missing"
            elif g["kind"] == "file":
                size = _save_size(g["size"])
            else:
                n = g["count"]
                size = f"{n} file{'' if n == 1 else 's'} · {_save_size(g['size'])}"
            top = QTreeWidgetItem([_save_path_display(g["dir"], install_dir), size])
            top.setData(0, Qt.ItemDataRole.UserRole, {"kind": g["kind"], "path": g["dir"],
                                                      "count": len(g["files"])})
            top.setToolTip(0, g["dir"])             # the full path the row shortens
            widest = max(widest, fm.horizontalAdvance(size))
            files = g["files"]
            for name, sz in files[:_SAVE_LIST_CHILD_CAP]:
                c = QTreeWidgetItem([name, _save_size(sz)])
                c.setData(0, Qt.ItemDataRole.UserRole,
                          {"kind": "file", "path": os.path.join(g["dir"], name)})
                c.setToolTip(0, os.path.join(g["dir"], name))
                top.addChild(c)
            if len(files) > _SAVE_LIST_CHILD_CAP:
                more = QTreeWidgetItem([f"… and {len(files) - _SAVE_LIST_CHILD_CAP} more", ""])
                more.setData(0, Qt.ItemDataRole.UserRole, {"kind": "more", "path": g["dir"]})
                top.addChild(more)
            self.addTopLevelItem(top)
        self.setColumnWidth(1, widest + 20 + 8)

    def _toggle(self, item, _col):
        if item.parent() is None and item.childCount():
            item.setExpanded(not item.isExpanded())

    def _menu(self, pos):
        item = self.itemAt(pos)
        data = (item.data(0, Qt.ItemDataRole.UserRole) or {}) if item else {}
        path = data.get("path") or ""
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())
        open_act = copy_act = None
        if path:
            folder = path if data.get("kind") in ("dir", "more") else os.path.dirname(path)
            open_act, _ = _make_menu_row(menu, "folder-open", "Open folder",
                                         disabled=not os.path.isdir(folder))
            menu.addAction(open_act)
            copy_act, _ = _make_menu_row(menu, "copy", "Copy path")
            menu.addAction(copy_act)
            menu.addSeparator()
        ref_act, _ = _make_menu_row(menu, "arrows-clockwise", "Refresh list")
        menu.addAction(ref_act)
        act = menu.exec(self.viewport().mapToGlobal(pos))
        if act is None:
            return
        if act == open_act and os.path.isdir(folder):
            subprocess.Popen(["xdg-open", folder])
        elif act == copy_act:
            QApplication.clipboard().setText(path)
        elif act == ref_act:
            self.refresh_requested.emit()


class ManualPathsDialog(_NAGODialog):
    """Select files/folders to back up manually for games ludusavi can't find."""

    def __init__(self, game: dict, paths: list, parent=None,
                 ok_label: str = "Back up now"):
        super().__init__(parent)
        self.setWindowTitle("Select save paths")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        _min_w = 540 + self._SHADOW * 2
        _min_h = 360 + self._SHADOW * 2
        self.setMinimumSize(_min_w, _min_h)
        self._paths = list(paths)
        self._game  = game
        self._start = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        layout = QVBoxLayout(root)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 18, 20, 16)

        title = QLabel("Select save paths")
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        lbl = QLabel(
            f"Select the files or folders that contain saves for "
            f"<b>{game.get('name','')}</b>.<br>"
            "These will be used for all future backups automatically."
        )
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        self._list = QListWidget()
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        for p in self._paths:
            self._list.addItem(p)
        layout.addWidget(self._list)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        add_folder = QPushButton("  Add folder…")
        add_folder.setIcon(ph_icon("folder-plus", 18))
        add_folder.setIconSize(QSize(18, 18))
        add_folder.setObjectName("secondary")
        add_folder.clicked.connect(self._add_folder)
        add_file = QPushButton("  Add file…")
        add_file.setIcon(ph_icon("file-plus", 18))
        add_file.setIconSize(QSize(18, 18))
        add_file.setObjectName("secondary")
        add_file.clicked.connect(self._add_file)
        self._remove_btn = QPushButton("  Remove")
        self._remove_btn.setIcon(ph_icon("trash", 18))
        self._remove_btn.setIconSize(QSize(18, 18))
        self._remove_btn.setObjectName("secondary")
        self._remove_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(add_folder)
        btn_row.addWidget(add_file)
        btn_row.addStretch()
        btn_row.addWidget(self._remove_btn)
        layout.addLayout(btn_row)

        dlg_btns = QHBoxLayout()
        dlg_btns.setSpacing(8)
        cancel = QPushButton("  Cancel")
        cancel.setIcon(ph_icon("x", 18))
        cancel.setIconSize(QSize(18, 18))
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        ok = QPushButton(f"  {ok_label}")
        ok.setIcon(ph_icon("floppy-disk", 18))
        ok.setIconSize(QSize(18, 18))
        ok.setObjectName("primary")
        ok.clicked.connect(self.accept)
        dlg_btns.addStretch()
        dlg_btns.addWidget(cancel)
        dlg_btns.addWidget(ok)
        layout.addLayout(dlg_btns)

        # Bottom-right resize handle. On Wayland (Qt6) QSizeGrip routes through
        # startSystemResize, the same primitive the main window uses.
        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)

        # Restore the saved dialog size, falling back to a sensible default.
        # Wrapped so a corrupt/hand-edited config.json can never break the dialog.
        _saved = load_config().get("manual_paths_dialog", {})
        try:
            w = int(_saved.get("width", 0))
            h = int(_saved.get("height", 0))
        except (ValueError, TypeError):
            w = h = 0
        if w >= _min_w and h >= _min_h:
            self.resize(w, h)
        else:
            self.resize(_min_w, 480 + self._SHADOW * 2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Park the grip at the dialogRoot's inner bottom-right corner, just
        # inside the shadow margin.
        if hasattr(self, "_grip"):
            s = self._SHADOW
            self._grip.move(
                self.width()  - s - self._grip.width(),
                self.height() - s - self._grip.height(),
            )
            self._grip.raise_()

    def done(self, r):
        # Persist the current size on every close path (OK / Cancel / Esc).
        try:
            cfg = load_config()
            cfg["manual_paths_dialog"] = {
                "width": self.width(), "height": self.height()
            }
            save_config(cfg)
        except Exception as e:
            _NAGOLog.session(f"[warn] could not save manual-paths dialog size: {e}")
        super().done(r)

    def _browse_start(self) -> str:
        if self._start:
            return self._start
        inst = (self._game.get("install_dir") or "").strip()
        if inst:
            return inst
        exe = (self._game.get("exe_path") or "").strip()
        return str(Path(exe).parent) if exe else str(Path.home())

    def _add_folder(self):
        picked = QFileDialog.getExistingDirectory(
            self, "Choose a save folder", self._browse_start()
        )
        if not picked:
            return
        self._start = picked
        if picked not in self._paths and not self._name_clash(picked):
            self._paths.append(picked)
            self._list.addItem(picked)

    def _add_file(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Choose save files", self._browse_start()
        )
        for f in files:
            if f not in self._paths and not self._name_clash(f):
                self._paths.append(f)
                self._list.addItem(f)
        if files:
            self._start = str(Path(files[0]).parent)

    def _name_clash(self, path: str) -> bool:
        """True (after telling the user) when `path` ends in the same name as
        an entry already listed — the backup stores each path under that name,
        so the two would overwrite each other."""
        name = Path(path).name
        other = next((p for p in self._paths if Path(p).name == name), "")
        if not other:
            return False
        NAGOMessageBox.warning(
            self, "Same Name",
            f'"{name}" is already in the list:\n{other}\n\n'
            "Two entries with the same name would overwrite each other in "
            "the backup. Pick their parent folder instead."
        )
        return True

    def _remove_selected(self):
        row = self._list.currentRow()
        if row < 0:
            return
        self._list.takeItem(row)
        self._paths.pop(row)

    def result_paths(self) -> list:
        return list(self._paths)
