"""Ownership and recovery decisions, using the caller's SQLite transaction."""

import difflib
import os
from pathlib import Path
import re

from .prefix_paths import directory_identity, has_wine_layout, prefix_directories
from .prefix import (
    _norm_prefix_path, _path_within, _prefix_folder_id, _prefix_folder_slug,
    derive_prefix_path, get_prefixes_root, resolve_prefix, slugify,
)


def history_prefix(con, h, gid, inferred=""):
    """Restore a recorded relationship even if another tool still borrows it.
    An inferred location carries no proof of ownership.
    """
    stored = (h.get("prefix_path") or "").strip()
    path = stored or inferred
    if not path:
        return str(fresh_prefix(con, h["name"], gid)), 1
    if not stored or not h.get("prefix_owned"):
        return path, 0
    want = _norm_prefix_path(path)
    rows = con.execute("""SELECT id, name, prefix_path FROM games WHERE id!=?
                         AND prefix_owned=1 AND game_type IN ('proton','gog')""", (gid,))
    for rid, name, pin in rows:
        if not pin and _prefix_folder_id(Path(want).name) != str(rid):
            continue
        other = pin or resolve_prefix(dict(id=rid, name=name), persist=False)
        if _norm_prefix_path(other) == want:
            return path, 0
    return path, 1


def selected_tool_prefix(game, choice):
    """Keep the original path and ownership when the selection is an alias."""
    if game.get("id"):
        current = resolve_prefix(game, persist=False)
        if _norm_prefix_path(choice) == _norm_prefix_path(current):
            return str(current), int(game.get("prefix_owned", 1) or 0)
    return choice, 0


def tool_prefix(con, game, name, choice, prepared=None):
    """Resolve the editor selection or verify a folder reserved by Run."""
    if choice:
        return selected_tool_prefix(game, choice)
    if prepared:
        path, expected = prepared
        identity = directory_identity(path)
        if not identity or identity[:2] != expected or not available(path, prefix_claims(con, game["id"])):
            raise OSError(f"The new tool prefix was replaced or claimed by another entry: {path}")
        return path, 1
    return str(fresh_prefix(con, name, game["id"], avoid=game.get("prefix_path"))), 1


def prefix_claims(con, gid, *, avoid=None):
    # No empty fallback on SQL failure. The caller must skip recovery.
    ids, roots, files = set(), set(), set()
    if avoid:
        roots.add(_norm_prefix_path(avoid))
    rows = con.execute("""SELECT id, prefix_path, exe_path, install_dir FROM games WHERE id!=?
                         UNION ALL SELECT NULL, prefix_path, exe_path, install_dir FROM history
                         UNION ALL SELECT NULL, target, NULL, NULL FROM prefix_moves WHERE game_id!=?""",
                       (gid, gid))
    for rid, pin, exe, folder in rows:
        if pin:
            roots.add(_norm_prefix_path(pin))
        elif rid is not None:
            ids.add(str(rid))
        for value in (exe, folder):
            if value and os.path.isabs(value):
                files.add(os.path.realpath(value))
    return ids, roots, files


def available(path, claims):
    ids, roots, files = claims
    real = _norm_prefix_path(path)
    return (_prefix_folder_id(Path(real).name) not in ids
            and not any(_path_within(real, p) or _path_within(p, real) for p in roots)
            and not any(_path_within(p, real) for p in files))


def fresh_prefix(con, name, gid, *, avoid=None):
    """A fresh add must not implicitly adopt a pre-existing folder on Skip."""
    target = derive_prefix_path(name, gid)
    claims = prefix_claims(con, gid, avoid=avoid)
    for index in range(1, 101):
        path = target if index == 1 else target.with_name(f"{slugify(name)}_{index}@{gid}")
        if not os.path.lexists(path) and available(path, claims):
            return path
    raise OSError(f"Could not find an unused prefix under {target.parent}")


def _valid(path):
    if (not path.is_absolute() or path.is_symlink() or not path.is_dir()
            or {"steamapps", "compatdata"} & set(Path(os.path.realpath(path)).parts)):
        return False
    return has_wine_layout(path, require_local=True)


def recovery_options(con, gid, name, archived, installed):
    """Return all distinct plausible folders, and the strongest archive matches."""
    claims = prefix_claims(con, gid)
    current = _norm_prefix_path(installed) if installed else ""
    choices, exact = {}, set()

    def consider(path, strong=False):
        key = _norm_prefix_path(path)
        if key != current and _valid(path) and available(path, claims):
            choices.setdefault(key, str(path))
            if strong:
                exact.add(choices[key])

    def title(s):
        return slugify(re.sub(r"^(the|a|an)\s+", "", s.strip().casefold()))

    wanted = title(name)
    for previous, folder in archived:
        old = title(previous or "")
        if folder and (old == wanted or difflib.SequenceMatcher(None, old, wanted).ratio() >= 0.85):
            consider(Path(folder), old == wanted)
    root = get_prefixes_root()
    if root.is_dir():
        slug = slugify(name).casefold()
        for candidate in prefix_directories(root):
            if _prefix_folder_slug(candidate.name).casefold() == slug:
                consider(candidate)
    return sorted(choices.values()), exact


def claim_recovered(con, gid, path, expected, current_pin):
    """Recheck after the prompt under a write lock. Never silently take ownership."""
    con.execute("BEGIN IMMEDIATE")
    if (not expected or directory_identity(path) != expected or not _valid(Path(path))
            or not available(path, prefix_claims(con, gid))):
        con.rollback()
        return False
    result = con.execute("UPDATE games SET prefix_path=?, prefix_owned=0 WHERE id=? AND prefix_path=?",
                         (path, gid, current_pin))
    if result.rowcount != 1:
        con.rollback()
        return False
    return True
