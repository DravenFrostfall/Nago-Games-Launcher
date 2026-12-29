"""Save-backup engine: every Ludusavi operation Nago performs, with no UI.

The Save backups tab, auto-backup on game exit and History backup all call
these functions (from a worker thread; each one blocks while Ludusavi runs)
and only display the result.

Design (see the rewrite design note):
  * A game is matched to a Ludusavi title ONCE (`match`), confirmed by the
    user, and stored (ludusavi_title + ludusavi_confirmed). Backups never
    search again.
  * Every operation runs in its own throwaway Ludusavi config folder, with
    the downloaded game database (manifest.yaml) linked in. No shared config
    file, so no global lock.
  * Nothing is ever written into a game's own folder. A renamed install
    folder is handled with a `customGames` entry (integration: extend,
    installDir: [<real folder>]) in that private config.
  * New backups live per game: <NAGO_SAVE_BACKUPS>/games/<id>/{manual,auto}.
    The saves a restore replaces go to before/ first.
    Custom paths backups sit next to them in custom/ (saves_ui.raw_backup).
    Backups made before the rewrite stay where they were and are still
    listed (read-only) and restorable.
"""

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .common import (
    LUDUSAVI_AUTO_BACKUPS, LUDUSAVI_BIN, LUDUSAVI_CONFIG_DIR, LUDUSAVI_HOME,
    LUDUSAVI_MANUAL_BACKUPS, NAGO_SAVE_BACKUPS,
)
from .logs import _NAGOLog
from .save_safety import file_state, rollback_files
from .prefix import prefix_location_error
from .saves import (
    _detect_renpy, _find_install_dir, _renpy_save_globs, ludusavi_roots_for_game,
    resolve_steam_prefix, save_prefix, wine_save_root,
)
from .tools import find_ludusavi


# ── Where things live ─────────────────────────────────────────────────────────
GAME_BACKUPS = NAGO_SAVE_BACKUPS / "games"          # new: one folder per game id
_SESSIONS = LUDUSAVI_HOME / "sessions"               # throwaway per-operation configs
_MANIFEST = LUDUSAVI_CONFIG_DIR / "manifest.yaml"    # the downloaded game database
_MANIFEST_MARK = LUDUSAVI_CONFIG_DIR / ".nago-manifest-checked"
_MANIFEST_MAX_AGE = 7 * 86400                        # refresh at most weekly
_FULL_LIMIT = "100"                                  # versions kept per game
_BEFORE_LIMIT = "10"                                 # copies made before a restore

KINDS = ("manual", "auto", "before")


def backup_root(game: dict, kind: str = "manual") -> Path:
    """This game's backup folder for one kind (see KINDS). Keyed on
    backup_key when set (a game re-added from History gets a new id but keeps
    its old key, so its backups stay its own), else on the id."""
    key = str(game.get("backup_key") or game.get("id") or "0")
    if not key.isdecimal() or (GAME_BACKUPS / key).is_symlink():
        raise ValueError("Invalid game backup folder.")
    return GAME_BACKUPS / key / (kind if kind in KINDS else "manual")


def legacy_roots() -> list:
    """(kind, folder) of the shared pre-rewrite backup folders."""
    return [("manual", LUDUSAVI_MANUAL_BACKUPS), ("auto", LUDUSAVI_AUTO_BACKUPS)]


def available() -> bool:
    """A Ludusavi binary exists (Nago's copy or a system one)."""
    return bool(find_ludusavi()) or LUDUSAVI_BIN.exists()


# ── Errors ────────────────────────────────────────────────────────────────────
class EngineError(Exception):
    """A Ludusavi call failed; the message is fit to show the user."""


# ── The game database (manifest) ──────────────────────────────────────────────
_manifest_lock = threading.Lock()


def _ensure_manifest() -> None:
    """Make sure the game database is on disk, refreshing it at most weekly.
    Done once per operation in Nago's main Ludusavi config folder, so the
    per-operation sessions can all run with --no-manifest-update. A failed
    refresh is fine as long as an older copy exists."""
    with _manifest_lock:
        have = _MANIFEST.is_file()
        try:
            last = _MANIFEST_MARK.stat().st_mtime
        except OSError:
            last = _MANIFEST.stat().st_mtime if have else 0.0
        if have and time.time() - last < _MANIFEST_MAX_AGE:
            return
        LUDUSAVI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run([_bin(), "--config", str(LUDUSAVI_CONFIG_DIR), "manifest", "update"],
                           capture_output=True, text=True, timeout=180)
        except Exception as e:
            _NAGOLog.session(f"[backup] game database refresh failed: {e}")
        try:
            _MANIFEST_MARK.touch()
        except OSError:
            pass
        if not _MANIFEST.is_file():
            raise EngineError("Couldn't download Ludusavi's game database. "
                              "Check your internet connection and try again.")


def manifest_checked_now() -> None:
    """Settings refreshed the game database: restart the weekly clock."""
    try:
        LUDUSAVI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _MANIFEST_MARK.touch()
    except OSError:
        pass


def _bin() -> str:
    return find_ludusavi() or str(LUDUSAVI_BIN)


# ── Per-operation config ──────────────────────────────────────────────────────
def _q(s) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _install_dir(game: dict) -> str:
    """The game's install folder ('' if unknown). Steam games are handled by
    their Steam root, so they never need one."""
    if (game.get("game_type") or "").strip() == "steam":
        return ""
    d = (game.get("install_dir") or "").strip()
    if d and Path(d).is_dir():
        return d
    exe = (game.get("exe_path") or "").strip()
    return _find_install_dir(exe) if exe else ""


def _custom_games(game: dict, titles, files=()) -> list:
    """customGames entries for the titles an operation names:
      * installDir: the real install folder, for titles whose database entry
        expects a different folder name (renamed copy). `extend` adds it next
        to the entry's own folder names; it never replaces the save rules.
      * files: Ren'Py save globs (Ren'Py games often aren't in the database),
        ONLY under the game's own Nago name. Attached to every candidate
        title, any random title "found" the Ren'Py saves during matching.
        `files` are exact paths to take along whatever the title says.
    """
    inst = _install_dir(game)
    folder = Path(inst).name if inst else ""
    globs = []
    exe = (game.get("exe_path") or "").strip()
    if exe and _detect_renpy(exe):
        globs = list(_renpy_save_globs(game) or [])
    out = []
    for t in titles:
        if not t:
            continue
        entry = {"name": t, "installDir": [], "files": []}
        if folder and folder != t:
            entry["installDir"].append(folder)
        if t == (game.get("name") or "").strip():
            entry["files"] = list(globs)
        entry["files"] += [glob.escape(str(f)) for f in files]
        if entry["installDir"] or entry["files"]:
            out.append(entry)
    return out


def _config_yaml(game: dict, titles, backup_path: Path | None = None,
                 redirects: list | None = None, files=()) -> str:
    roots = ludusavi_roots_for_game(game)
    bp = str(backup_path or GAME_BACKUPS)
    lines = ["roots:"]
    if roots:
        for r in roots:
            lines += [f"  - path: {_q(r['path'])}", f"    store: {r['store']}"]
    else:
        lines.append("  []")
    lines += ["backup:", f"  path: {_q(bp)}", "restore:", f"  path: {_q(bp)}"]
    if redirects:
        lines.append("redirects:")
        for rd in redirects:
            lines += ["  - kind: restore", f"    source: {_q(rd['source'])}",
                      f"    target: {_q(rd['target'])}"]
    cgs = _custom_games(game, titles, files)
    if cgs:
        lines.append("customGames:")
        for cg in cgs:
            lines += [f"  - name: {_q(cg['name'])}", "    integration: extend"]
            if cg["installDir"]:
                lines.append("    installDir:")
                lines += [f"      - {_q(d)}" for d in cg["installDir"]]
            if cg["files"]:
                lines.append("    files:")
                lines += [f"      - {_q(g)}" for g in cg["files"]]
    return "\n".join(lines) + "\n"


def _sweep_sessions() -> None:
    """Remove session folders left by a crash (older than an hour)."""
    try:
        for d in _SESSIONS.iterdir():
            try:
                if time.time() - d.stat().st_mtime > 3600:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


class _Session:
    """One throwaway Ludusavi config folder for one operation."""

    def __init__(self, game: dict, titles=(), backup_path: Path | None = None,
                 redirects: list | None = None, files=()):
        self.game, self.titles = game, [t for t in titles if t]
        self.backup_path, self.redirects = backup_path, redirects
        self.files = files
        self.dir: Path | None = None

    def __enter__(self):
        _ensure_manifest()
        # The old code's planted .ludusavi.yaml would add its own entries to
        # every scan of this game; gone before the first one.
        remove_planted_manifest(self.game)
        _SESSIONS.mkdir(parents=True, exist_ok=True)
        _sweep_sessions()
        self.dir = Path(tempfile.mkdtemp(prefix="op-", dir=str(_SESSIONS)))
        try:
            os.symlink(_MANIFEST, self.dir / "manifest.yaml")
            self.rewrite()
        except Exception:
            # Context managers receive no __exit__ if __enter__ raises.
            shutil.rmtree(self.dir, ignore_errors=True)
            raise
        return self

    def rewrite(self, redirects: list | None = None, titles=None):
        if redirects is not None:
            self.redirects = redirects
        if titles is not None:
            self.titles = [t for t in titles if t]
        (self.dir / "config.yaml").write_text(
            _config_yaml(self.game, self.titles, self.backup_path, self.redirects,
                         self.files),
            encoding="utf-8")

    def __exit__(self, *_exc):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, args: list, timeout: int = 300, ok_empty: bool = False) -> dict:
        """Run one Ludusavi --api command; returns its JSON. Titles go after
        "--", or one starting with a dash reads as an option. Raises EngineError
        when there is no JSON at all (ok_empty: return {} instead)."""
        cmd = [_bin(), "--config", str(self.dir), "--no-manifest-update"] + list(args)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise EngineError("Ludusavi took too long and was stopped.")
        except OSError as e:
            raise EngineError(f"Couldn't run Ludusavi: {e}")
        if p.returncode and "--force" in args:
            raise EngineError(f"Ludusavi failed with exit code {p.returncode}.")
        out = (p.stdout or "").strip()
        if out:
            try:
                return json.loads(out)
            except ValueError:
                pass
        if ok_empty:
            return {}
        err = (p.stderr or "").strip().splitlines()
        raise EngineError(err[-1] if err else f"Ludusavi exited with code {p.returncode}.")


def _games(data: dict) -> dict:
    g = data.get("games") if isinstance(data, dict) else None
    return g if isinstance(g, dict) else {}


def _file_count(entry) -> int:
    if not isinstance(entry, dict):
        return 0
    return sum(1 for i in (entry.get("files") or {}).values()
               if not (isinstance(i, dict) and i.get("ignored")))


# ── Matching ──────────────────────────────────────────────────────────────────
@dataclass
class Match:
    title: str = ""            # best guess ('' = nothing usable)
    files: int = 0             # save files that guess finds right now
    strong: bool = False       # came from an ID / exact / normalized name step
    step: str = ""             # which step found it (for the log / hover text)
    suggestions: list = field(default_factory=list)   # [(title, files)], best first


def _save_counts(s: _Session, titles: list) -> dict:
    """{title: save files found} for many titles in ONE Ludusavi call."""
    if not titles:
        return {}
    s.rewrite(titles=titles)
    data = s.run(["backup", "--preview", "--api", "--"] + titles, timeout=300, ok_empty=True)
    found = {t: _file_count(e) for t, e in _games(data).items()}
    return {t: found.get(t, 0) for t in titles}


def _find(s: _Session, args: list) -> list:
    """Titles from one `find` call, best score first."""
    data = s.run(["find", "--api"] + args, timeout=120, ok_empty=True)
    items = []
    for t, e in _games(data).items():
        sc = e.get("score") if isinstance(e, dict) else None
        items.append((t, float(sc) if isinstance(sc, (int, float)) else 1.0))
    items.sort(key=lambda x: -x[1])
    return [t for t, _ in items]


_FUZZY_MIN = 0.8      # fuzzy hits below this are noise ("Hellboy" for "Hold Me Tight")
_FUZZY_MAX = 8


def _fuzzy(s: _Session, query: str) -> list:
    data = s.run(["find", "--api", "--multiple", "--fuzzy", "--", query], timeout=120, ok_empty=True)
    items = [(t, float((e or {}).get("score") or 0)) for t, e in _games(data).items()]
    items = [x for x in items if x[1] >= _FUZZY_MIN]
    items.sort(key=lambda x: -x[1])
    return [t for t, _ in items[:_FUZZY_MAX]]


def match(game: dict) -> Match:
    """Find this game's Ludusavi title. Steps, stopping at the first whose
    candidates actually have save files on disk:
        1 Steam / GOG ID   2 exact name   3 normalized name
        4 folder name      5 normalized folder name   6 fuzzy name
    1-3 are strong; 4-6 weak (shown, never trusted without the user's OK).
    If no step finds saves, the strongest hit is still returned (with 0 files:
    a real game that simply hasn't been played yet)."""
    from .stores import resolve_gog_id   # late: stores imports the old saves module
    name = (game.get("name") or "").strip()
    gt = (game.get("game_type") or "").strip()
    inst = _install_dir(game)
    folder = Path(inst).name if inst else ""

    steps = []
    if gt == "steam" and (game.get("exe_path") or "").strip():
        steps.append(("Steam ID", True, ["--steam-id", game["exe_path"].strip()]))
    gog_id = resolve_gog_id(game)
    if gog_id:
        steps.append(("GOG ID", True, ["--multiple", "--gog-id", gog_id]))
    if name:
        steps.append(("exact name", True, ["--", name]))
        steps.append(("name", True, ["--multiple", "--normalized", "--", name]))
    if folder and folder != name:
        steps.append(("folder name", False, ["--", folder]))
        steps.append(("folder name", False, ["--multiple", "--normalized", "--", folder]))

    result = Match()
    seen: dict = {}          # title -> files, in the order found
    first_hit = None         # (title, strong, step) of the first title found at all
    with _Session(game) as s:
        def _try(label, strong, titles):
            nonlocal first_hit
            new = [t for t in titles if t not in seen]
            seen.update(_save_counts(s, new))
            if titles and first_hit is None:
                first_hit = (titles[0], strong, label)
            best = max(titles, key=lambda t: seen.get(t, 0), default="")
            if best and seen.get(best, 0) > 0:
                result.title, result.files = best, seen[best]
                result.strong, result.step = strong, label
                return True
            return False

        done = False
        for label, strong, args in steps:
            if _try(label, strong, _find(s, args)):
                done = True
                break
        if not done and name and exe_is_renpy(game):
            # Ren'Py game the database doesn't know: its own name, with the
            # save globs as a custom entry. Before fuzzy: a known save folder
            # beats a guessed title.
            seen.pop(name, None)
            done = _try("Ren'Py saves", True, [name])
        if not done and name:
            done = _try("fuzzy name", False, _fuzzy(s, name))
        if not done and first_hit and first_hit[1]:
            result.title, result.files = first_hit[0], 0
            result.strong, result.step = True, first_hit[2]
        # Fill the dropdown with the same series first (the usual mix-up:
        # RDR vs RDR 2); loosely similar names only when there's no series.
        series = _series_titles(name, result.title)
        seen.update(_save_counts(s, [t for t in series if t not in seen]))
        if not series and len(seen) < 4 and name:
            extra = [t for t in _fuzzy(s, name) if t not in seen][:4]
            seen.update(_save_counts(s, extra))

    # The match first, then anything with saves, then the series, then the rest.
    order = {t: i for i, t in enumerate(seen)}
    in_series = set(series)
    rest = sorted((t for t in seen if t != result.title),
                  key=lambda t: (-seen[t], t not in in_series, order[t]))
    result.suggestions = ([(result.title, result.files)] if result.title else []) + \
        [(t, seen[t]) for t in rest]
    result.suggestions = result.suggestions[:_FUZZY_MAX]
    _NAGOLog.session(f"[backup][match] {name!r}: {result.title!r} ({result.step}, "
                     f"{result.files} files) suggestions={result.suggestions}")
    return result


_ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii",
          "xiii", "xiv", "xv", "xvi", "xvii", "xviii", "xix", "xx"}
_EDITION_WORDS = {"remastered", "remaster", "definitive", "edition", "enhanced", "complete",
                  "goty", "game", "of", "the", "year", "directors", "director's", "cut",
                  "deluxe", "gold", "ultimate", "anniversary", "hd", "redux", "special",
                  "legendary", "remake", "collection", "trilogy"}


def _series_titles(name: str, current: str = "") -> list:
    """Up to 6 titles from the same series as the game's name and its current
    match ("Kingdom Come: Deliverance II" -> "Kingdom Come: Deliverance", ...),
    the current match itself left out."""
    series = []
    for base in dict.fromkeys(_series_base(t) for t in (name, current) if t):
        if base:
            series += [t for t in _title_hits(base, 10) if t not in series]
    return [t for t in series if t != current][:6]


def related(game: dict, current: str = "") -> list:
    """The match dropdown's series entries: [(title, save files)], games
    with saves here first. Runs when the dropdown opens, so the list has
    real alternatives even after a search pick."""
    titles = _series_titles((game.get("name") or "").strip(), current)
    if current:
        titles.append(current)          # its own count, for the list
    if not titles:
        return []
    with _Session(game) as s:
        counts = _save_counts(s, titles)
    order = {t: i for i, t in enumerate(titles)}
    return sorted(((t, counts.get(t, 0)) for t in titles),
                  key=lambda x: (x[1] <= 0, order[x[0]]))


def _series_base(title: str) -> str:
    """A title without its subtitle, sequel number and edition words:
    "The Witcher 3: Wild Hunt" -> "The Witcher", "Red Dead Redemption 2" ->
    "Red Dead Redemption", "Skyrim Special Edition" -> "Skyrim". '' when
    too little is left to search on."""
    t = title
    for sep in (":", " - ", " – ", " — "):
        if sep in t:
            t = t.split(sep, 1)[0]
    words = t.split()
    while len(words) > 1:
        w = words[-1].lower().strip(".,!?()[]")
        if w.isdigit() or w in _ROMAN or w in _EDITION_WORDS:
            words.pop()
        else:
            break
    base = " ".join(words).strip()
    return base if len(_norm(base)) >= 3 else ""


def exe_is_renpy(game: dict) -> bool:
    exe = (game.get("exe_path") or "").strip()
    return bool(exe) and _detect_renpy(exe)


_titles_cache: dict = {"mtime": None, "titles": [], "norm": []}
_titles_lock = threading.Lock()


def _norm(t: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in t.lower()).split())


def _all_titles() -> tuple:
    """Every game title in the database, with a normalized copy for
    searching. Read once per database version (top-level keys of
    manifest.yaml; ~50,000 lines, well under a second)."""
    with _titles_lock:
        try:
            mt = _MANIFEST.stat().st_mtime
        except OSError:
            return [], []
        if _titles_cache["mtime"] != mt:
            titles = []
            with open(_MANIFEST, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line or line[0] in " \t#-\n" or not line.rstrip().endswith(":"):
                        continue
                    k = line.rstrip()[:-1]
                    if len(k) >= 2 and k[0] == '"' and k[-1] == '"':
                        try:
                            k = json.loads(k)
                        except ValueError:
                            k = k[1:-1]
                    elif len(k) >= 2 and k[0] == "'" and k[-1] == "'":
                        k = k[1:-1].replace("''", "'")
                    if k:
                        titles.append(k)
            _titles_cache.update(mtime=mt, titles=titles, norm=[_norm(t) for t in titles])
        return _titles_cache["titles"], _titles_cache["norm"]


def _title_hits(query: str, limit: int = 12) -> list:
    """Titles containing every word of the query, best first: exact, then
    starts with it, then words that start with the query's words, then the
    rest; shorter titles first within each."""
    q = _norm(query)
    words = q.split()
    if not words:
        return []
    titles, norm = _all_titles()
    scored = []
    for t, n in zip(titles, norm):
        if not all(w in n for w in words):
            continue
        tw = n.split()
        if n == q:
            rank = 0
        elif n.startswith(q):
            rank = 1
        elif all(any(x.startswith(w) for x in tw) for w in words):
            rank = 2
        else:
            rank = 3
        scored.append((rank, len(n), t))
    scored.sort()
    return [t for _r, _l, t in scored[:limit]]


def search(game: dict, query: str) -> list:
    """The match dropdown's search: [(title, save files)]. Matches part of a
    name ("silksong" finds "Hollow Knight: Silksong"); when nothing contains
    it, Ludusavi's own loose matching catches typos."""
    query = (query or "").strip()
    if not query:
        return []
    with _Session(game) as s:
        titles = _title_hits(query)
        if not titles:                  # nothing contains it: likely a typo
            for t in _fuzzy(s, query):
                if t not in titles:
                    titles.append(t)
        titles = titles[:12]
        counts = _save_counts(s, titles)
    # Keep the name ranking; games that have saves here go first.
    order = {t: i for i, t in enumerate(titles)}
    return sorted(((t, counts.get(t, 0)) for t in titles),
                  key=lambda x: (x[1] <= 0, order[x[0]]))


# ── Preview / backup ──────────────────────────────────────────────────────────
def preview(game: dict, title: str) -> dict:
    """What a backup would take: {path: bytes}."""
    if not title:
        return {}
    with _Session(game, [title]) as s:
        data = s.run(["backup", "--preview", "--api", "--", title], timeout=300, ok_empty=True)
    files = {}
    for e in _games(data).values():
        for p, info in ((e or {}).get("files") or {}).items():
            info = info if isinstance(info, dict) else {}
            if not info.get("ignored"):
                files[p] = int(info.get("bytes", 0) or 0)
    return files


_game_locks: dict = {}
_game_locks_guard = threading.Lock()


def _lock_for(game: dict) -> threading.Lock:
    with _game_locks_guard:
        return _game_locks.setdefault(str(game.get("backup_key") or game.get("id")), threading.Lock())


def _operation_game(game: dict) -> dict:
    """Keep the same prefix through Ludusavi preview, config rewrites and writes."""
    if game.get("game_type") not in ("proton", "gog"):
        return game
    base = save_prefix(game)
    if base is None:
        raise EngineError("No Wine prefix is selected for this game.")
    error = prefix_location_error(base)
    if error:
        raise EngineError(error)
    return dict(game, prefix_path=str(base))


def backup(game: dict, title: str, kind: str = "manual") -> dict:
    """Back up one game. Returns {fileCount, totalBytes, anyFailed, title,
    root}. fileCount 0 means the match found nothing to back up."""
    if not title:
        raise EngineError("This game has no Ludusavi match yet.")
    game = _operation_game(game)
    root = backup_root(game, kind)
    root.mkdir(parents=True, exist_ok=True)
    with _lock_for(game), _Session(game, [title], backup_path=root) as s:
        data = s.run(["backup", "--api", "--force", "--full-limit", _FULL_LIMIT,
                      "--path", str(root), "--", title], timeout=900)
    overall = data.get("overall") or {}
    games = list(_games(data).values())
    # A save deleted since the last backup is listed too, as Removed.
    n = sum(_file_count(e) - sum(1 for i in ((e or {}).get("files") or {}).values()
                                 if isinstance(i, dict) and i.get("change") == "Removed"
                                 and not i.get("ignored")) for e in games)
    out = {"fileCount": n, "totalBytes": int(overall.get("totalBytes", 0) or 0),
           "anyFailed": bool((data.get("errors") or {}).get("someGamesFailed")),
           "title": title, "root": str(root), "kind": kind,
           # Same as the newest backup: Ludusavi made no new one.
           "unchanged": bool(n) and all((e or {}).get("change") == "Same" for e in games)}
    _NAGOLog.session(f"[backup] {game.get('name')!r} as {title!r} ({kind}): "
                     f"{n} files, {out['totalBytes']} bytes"
                     + (", unchanged" if out["unchanged"] else ""))
    return out


backup.writes_saves = True


def _backup_before(game: dict, title: str, files: list, source: Path) -> None:
    """Copy the saves a restore is about to replace into before/. Raises unless
    every one of `files` is in it, or in the newest backup already. Call with
    the game's lock held. source: the folder restored from."""
    root = backup_root(game, "before")
    want = {os.path.realpath(f) for f in files}

    def _holds(data, changes=None) -> bool:
        got = [(p, i or {}) for e in _games(data).values() for p, i in ((e or {}).get("files") or {}).items()]
        got = [(p, i) for p, i in got if not i.get("ignored") and not i.get("failed")]
        return (want <= {os.path.realpath(p) for p, i in got if i.get("change") != "Removed"}
                and (changes is None or all(i.get("change") in changes for _p, i in got)))

    try:
        with _Session(game, [title], backup_path=root, files=sorted(files)) as s:
            for kind in KINDS:
                other = backup_root(game, kind)
                if other.is_dir() and _holds(s.run(
                        ["backup", "--preview", "--api", "--path", str(other), "--", title],
                        timeout=300, ok_empty=True), ("Same",)):
                    return
            root.mkdir(parents=True, exist_ok=True)
            # Restoring one of these: it must not be dropped to make room.
            limit = _FULL_LIMIT if source == root else _BEFORE_LIMIT
            data = s.run(["backup", "--api", "--force", "--full-limit", limit,
                          "--path", str(root), "--", title], timeout=900)
    except (EngineError, OSError) as exc:
        raise EngineError("Nothing was restored. Your current saves couldn't be "
                          f"backed up first:\n{exc}") from exc
    if (data.get("errors") or {}).get("someGamesFailed") or not _holds(data):
        raise EngineError("Nothing was restored. Some of your current saves couldn't "
                          "be backed up first.")
    _NAGOLog.session(f"[backup] {game.get('name')!r}: current saves kept in {root}")


# ── Versions ──────────────────────────────────────────────────────────────────
def _roots_to_list(game: dict) -> list:
    """(kind, folder, legacy) for every place this game's backups may be."""
    out = [(k, backup_root(game, k), False) for k in KINDS]
    out += [(k, p, True) for k, p in legacy_roots()]
    return out


def _titles_in(root: Path, *, recovery=False) -> list:
    """Ludusavi titles backed up in one folder, read from each game folder's
    mapping.yaml ("name: <title>"). Listing a folder without naming titles
    makes Ludusavi check its whole game database (minutes), so the titles
    are read here and listed one by one."""
    out = []
    try:
        # Keep user-linked backups visible in their own library entry. A
        # cross-install search must not follow links into someone else's saves.
        subs = sorted(p for p in root.iterdir() if (not recovery or not p.is_symlink()) and p.is_dir())
    except OSError:
        return out
    for sub in subs:
        try:
            mapping = sub / "mapping.yaml"
            if (recovery and mapping.is_symlink()) or not mapping.is_file():
                continue
            with open(mapping, encoding="utf-8", errors="replace") as f:
                head = [next(f, "") for _ in range(5)]
        except OSError:
            continue
        for line in head:
            if line.startswith("name:"):
                v = line[5:].strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1].replace("''", "'") if v[0] == "'" else json.loads(v)
                if v and v not in out:
                    out.append(v)
                break
    return out


def versions(game: dict, title: str) -> list:
    """Every backup of this game, newest first. Each: {name, when (aware
    datetime or None), locked, kind, root, legacy, title}. `name` + `root` +
    `title` go to restore().

    The game's own folders are listed whole, whatever title each backup was
    made under: change the match and the earlier backups are still there.
    The old shared folders hold every game, so only `title` is read there."""
    out = []
    with _Session(game, [title] if title else []) as session:
        for kind, root, legacy in _roots_to_list(game):
            if not root.is_dir():
                continue
            titles = ([title] if title else []) if legacy else _titles_in(root)
            for t in titles:
                out.extend(_list_versions(session, kind, root, legacy, t))
    return sorted(out, key=_version_time, reverse=True)


def _version_time(v):
    return v["when"].timestamp() if v["when"] else 0.0


def _list_versions(s, kind, root, legacy, t, *, exact=False):
    from datetime import datetime
    out = []
    data = s.run(["backups", "--api", "--path", str(root), "--", t],
                 timeout=120, ok_empty=True)
    g = _games(data)
    entry = g.get(t)
    if not exact and not entry and len(g) == 1:
        entry = next(iter(g.values()))
    for b in ((entry or {}).get("backups") or []):
        if not isinstance(b, dict) or not str(b.get("name") or "").strip():
            continue
        when = None
        try:
            when = datetime.fromisoformat(str(b.get("when") or "")).astimezone()
        except ValueError:
            pass
        out.append({"name": str(b["name"]).strip(), "when": when,
                    "locked": bool(b.get("locked")), "kind": kind,
                    "root": str(root), "legacy": legacy, "title": t})
    return out


def _recovery_roots(game, title):
    """A fresh install can have a new ID even when the old saves were kept.
    History and detached folders are read-only sources. Never borrow from
    another live entry, including one that inherited an older backup key."""
    from .db import db_con
    if not title or game.get("game_type") not in ("proton", "gog") or not GAME_BACKUPS.is_dir():
        return
    with closing(db_con()) as con:
        if not con.execute("SELECT 1 FROM games WHERE id=? AND ludusavi_title=? "
                           "AND ludusavi_confirmed=1", (game["id"], title)).fetchone():
            return
        used = {str(key or gid) for gid, key in con.execute("SELECT id, backup_key FROM games")}
    used.add(backup_root(game).parent.name)
    for folder in GAME_BACKUPS.iterdir():
        if not folder.name.isdecimal() or folder.name in used or folder.is_symlink():
            continue
        for kind in KINDS:
            root = folder / kind
            if root.is_symlink() or not root.is_dir():
                continue
            try:
                if title in _titles_in(root, recovery=True):
                    yield kind, root
            except ValueError as exc:
                _NAGOLog.session(f"[backup] Invalid mapping in {root}: {exc}")


def versions_for_restore(game, title):
    out = versions(game, title)
    try:
        for kind, root in _recovery_roots(game, title):
            try:
                with _Session(game, [title], backup_path=root) as session:
                    rows = _list_versions(session, kind, root, False, title, exact=True)
                out.extend(dict(v, recovery=root.parent.name) for v in rows)
            except (EngineError, OSError, ValueError) as exc:
                _NAGOLog.session(f"[backup] Cannot read {root}: {exc}")
    except (sqlite3.Error, OSError) as exc:
        _NAGOLog.session(f"[backup] Cannot check previous installs: {exc}")
    return sorted(out, key=_version_time, reverse=True)


def _check_recovery(game, title, version, plan):
    if not (version or {}).get("recovery"):
        return
    root = Path(version["root"])
    if (version["recovery"] != root.parent.name
            or (version["kind"], root) not in _recovery_roots(game, title)):
        raise EngineError("The previous backup or game match changed. Reopen Save backups.")
    prefix = _prefix_now(game)
    if not prefix or not plan["files"]:
        raise EngineError("No current prefix or save files found.")
    drive = Path(prefix) / "drive_c"
    if not drive.is_dir() or drive.is_symlink():
        raise EngineError("Open the game once to initialize its Wine prefix before restoring.")
    resolved_drive = drive.resolve(strict=True)
    identity = resolved_drive.stat()
    plan["drive_identity"] = (str(resolved_drive), identity.st_dev, identity.st_ino)
    for path in map(Path, plan["files"]):
        if (".." in path.parts or not path.is_relative_to(drive)
                or not path.resolve().is_relative_to(resolved_drive)):
            raise EngineError("This backup includes files outside the current Wine prefix.")
    plan["destination"] = str(drive)


# ── Restore ───────────────────────────────────────────────────────────────────
def _prefix_now(game: dict) -> str:
    """Folder holding drive_c for this game right now ('' = no prefix)."""
    gt = (game.get("game_type") or "").strip()
    if gt in ("proton", "gog"):
        target = wine_save_root(game)
        return str(target) if target else ""
    if gt == "steam":
        p = resolve_steam_prefix((game.get("exe_path") or "").strip())
        return str(p) if p else ""
    return ""


def _retarget(path: str, redirects: list) -> str:
    for rd in redirects:
        src, tgt = rd["source"].rstrip("/"), rd["target"].rstrip("/")
        if path == src or path.startswith(src + "/"):
            return tgt + path[len(src):]
    return path


def restore_plan(game: dict, title: str, version: dict | None = None) -> dict:
    """What restoring would do, without doing it: {files: [target paths],
    overwrite: n files that exist and differ, redirects: [...]}. A backup made
    in an older prefix (game re-added) is retargeted to the current one."""
    title = (version or {}).get("title") or title
    game = _operation_game(game)
    root = Path(version["root"]) if version else backup_root(game)
    args = ["restore", "--preview", "--api", "--path", str(root)]
    if version and version.get("name") and version["name"] != ".":
        args += ["--backup", version["name"]]
    with _Session(game, [title], backup_path=root) as s:
        data = s.run(args + ["--", title], timeout=300, ok_empty=True)
    plan = _plan_from(game, data)
    _check_recovery(game, title, version, plan)
    return plan


def _plan_from(game: dict, data: dict) -> dict:
    if (data.get("errors") or {}).get("someGamesFailed"):
        raise EngineError("Ludusavi could not preview all saves.")
    baked = []
    for e in _games(data).values():
        for p, info in ((e or {}).get("files") or {}).items():
            if not isinstance(info, dict) or not info.get("ignored"):
                baked.append(p)
    redirects = []
    cur = _prefix_now(game)
    sources = {p.partition("/drive_c/")[0] for p in baked if "/drive_c/" in p}
    if sources and game.get("game_type") in ("proton", "gog"):
        if not cur:
            raise EngineError("No Wine prefix is selected for this game.")
        error = prefix_location_error(cur)
        if error:
            raise EngineError(error)
    if cur:
        cur_real = os.path.realpath(cur)
        for src in sorted(sources):
            if os.path.realpath(src) != cur_real:
                redirects.append({"source": src, "target": cur})
    targets = [_retarget(p, redirects) for p in baked]
    # "Same" refers to the baked path, not necessarily the redirected file.
    state = {target: file_state(target) for target in targets}
    return {"files": targets, "overwrite": sum(v is not None for v in state.values()),
            "redirects": redirects, "state": state}


def backup_names(game: dict, title: str, root) -> set:
    """Names of the backups Ludusavi sees in one folder (after an index
    edit, to check it still reads it)."""
    with _Session(game, [title], backup_path=Path(root)) as s:
        data = s.run(["backups", "--api", "--path", str(root), "--", title],
                     timeout=60, ok_empty=True)
    g = _games(data)
    entry = g.get(title) or (next(iter(g.values())) if len(g) == 1 else None)
    return {str(b.get("name")) for b in ((entry or {}).get("backups") or [])
            if isinstance(b, dict)}


def version_size(game: dict, title: str, root: str, name: str) -> tuple:
    """(file count, total bytes) of one backup version, read through
    ludusavi (a restore preview) rather than by walking its folder."""
    args = ["restore", "--preview", "--api", "--path", str(root)]
    if name and name != ".":
        args += ["--backup", name]
    with _Session(game, [title], backup_path=Path(root)) as s:
        data = s.run(args + ["--", title], timeout=120, ok_empty=True)
    count = sum(len((e or {}).get("files") or {}) for e in _games(data).values())
    return count, int((data.get("overall") or {}).get("totalBytes", 0) or 0)


def _verify_restore_prefix(game):
    """The editor and worker keep snapshots, so re-read the assignment before writing."""
    if game.get("game_type") not in ("proton", "gog"):
        return
    from .db import db_get_game
    current = db_get_game(game["id"])
    if (not current or current.get("game_type") not in ("proton", "gog")
            or save_prefix(current) != Path(game["prefix_path"])):
        raise EngineError("The game's Wine prefix changed. Reopen Save backups and review the destination.")


def restore(game: dict, title: str, version: dict | None = None, approved=None) -> dict:
    """Restore one version (None = newest manual). Returns {fileCount,
    totalBytes, anyFailed, redirected}."""
    title = (version or {}).get("title") or title
    if not title:
        raise EngineError("This game has no Ludusavi match yet.")
    game = _operation_game(game)
    root = Path(version["root"]) if version else backup_root(game)
    sel = ["--backup", version["name"]] if version and version.get("name") not in (None, "", ".") else []
    with _lock_for(game), _Session(game, [title], backup_path=root) as s:
        plan = _plan_from(game, s.run(["restore", "--preview", "--api", "--path", str(root)]
                                      + sel + ["--", title], timeout=300, ok_empty=True))
        _check_recovery(game, title, version, plan)
        if (version or {}).get("recovery") and approved is None:
            raise EngineError("Review this previous installation before restoring.")
        if not plan["files"]:
            raise EngineError("That backup has no files to restore.")
        if approved is not None and approved != plan:
            raise EngineError("The save files or destinations changed. Review the restore again.")
        if approved is None and plan["overwrite"]:
            raise EngineError("Review existing saves before restoring.")
        if plan["redirects"]:
            s.rewrite(redirects=plan["redirects"])
            for rd in plan["redirects"]:
                _NAGOLog.session(f"[backup][restore] redirect {rd['source']} -> {rd['target']}")
        _verify_restore_prefix(game)
        replaced = [f for f, state in plan["state"].items() if state is not None]
        if replaced:
            _backup_before(game, title, replaced, root)
        with rollback_files(plan["files"]):
            data = s.run(["restore", "--api", "--force", "--path", str(root)] + sel + ["--", title],
                         timeout=900)
            failed = any((data.get("errors") or {}).values())
            restored = sum(_file_count(e) for e in _games(data).values())
            if failed or restored < len(plan["files"]):
                raise EngineError("Incomplete restore. Previous save files recovered.")
    overall = data.get("overall") or {}
    return {"fileCount": sum(_file_count(e) for e in _games(data).values()),
            "totalBytes": int(overall.get("totalBytes", 0) or 0),
            "anyFailed": bool((data.get("errors") or {}).get("someGamesFailed")),
            "redirected": bool(plan["redirects"])}


restore.writes_saves = True


# ── Cleanup of the old approach ───────────────────────────────────────────────
_OLD_MARKER = "# nago-launcher-managed"     # saves_ui._NAGO_MANIFEST_MARKER


def remove_planted_manifest(game: dict) -> None:
    """Delete a .ludusavi.yaml the old code left in the game's folder, but only
    one carrying Nago's marker; a developer's own file is never touched."""
    inst = _install_dir(game)
    if not inst:
        return
    f = Path(inst) / ".ludusavi.yaml"
    try:
        if f.is_file() and _OLD_MARKER in f.read_text(encoding="utf-8", errors="replace")[:256]:
            f.unlink()
            _NAGOLog.session(f"[backup] removed old Nago manifest: {f}")
    except OSError:
        pass
