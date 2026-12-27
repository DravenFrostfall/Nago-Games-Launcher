"""NAGO's JSON profile. SQLite game rows and sign-in tokens live separately."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import MappingProxyType

from .common import CFG_PATH


# Apply defaults on read. A missing key in an existing profile must stay
# missing on disk until the component that owns it saves a value.
DEFAULTS = MappingProxyType({
    "sgdb_key": "",
    "steam_api_key": "",
    "default_proton": "",
    "umu_default_enabled": True,
    "global_env": "",
    "prefixes_path": "",
    "prefix_scale": "auto",
    "per_game_shader_cache": False,
    "protonfixes": True,
    "comet_username": "",
    "nwjs_path": "",
    "optiscaler_channel": "stable",
    "theme": "dark",
    "accent_color": "#4f46e5",
    "card_width": 180,
    "show_play_button": True,
    "show_rating": True,
    "smooth_scroll": True,
    "card_hover_details": True,
    "tray_on_game_run": False,
    "tray_on_close": False,
    "tray_show_on_exit": True,
    "tray_menu_icons": True,
    "controllers_off_on_exit": False,
    "last_view": "library",
    "last_category_id": None,
    "logs_drawer_h": 300,
})
CARD_WIDTH_MIN = 140
CARD_WIDTH_MAX = 280
_FIRST_RUN = ("sgdb_key", "steam_api_key", "default_proton", "umu_default_enabled",
              "global_env", "accent_color", "card_width")

_config_lock = threading.RLock()
_config_cache: dict | None = None


def _profile_locked() -> dict:
    """Return the private cache. Call only while holding _config_lock."""
    global _config_cache
    if _config_cache is None:
        try:
            with CFG_PATH.open(encoding="utf-8") as f:
                profile = json.load(f)
        except FileNotFoundError:
            profile = {key: DEFAULTS[key] for key in _FIRST_RUN}
        if not isinstance(profile, dict):
            raise ValueError("Expected a JSON object in config.json")
        _config_cache = profile
    return _config_cache


def set_aside_damaged() -> "Path | None":
    """Startup only: move a config.json that can't be read out of the way, so
    NAGO opens with default settings instead of failing on every start.
    Returns where the damaged file went, None when the profile is fine.

    Reads elsewhere still raise on a damaged file and never replace it."""
    with _config_lock:
        try:
            _profile_locked()
            return None
        except ValueError:      # bad JSON, bad UTF-8 or not an object
            dest = CFG_PATH.with_name(f"config-damaged-{time.strftime('%Y%m%d-%H%M%S')}.json")
            if dest.exists():
                dest = dest.with_stem(f"{dest.stem}-{time.time_ns()}")
            CFG_PATH.rename(dest)
            return dest


def load_config() -> dict:
    """Return an independent snapshot for editing or passing to a worker."""
    with _config_lock:
        return deepcopy(_profile_locked())


def read_config(key: str, default=None):
    """Read one value from the latest profile without copying unrelated keys."""
    with _config_lock:
        return deepcopy(_profile_locked().get(key, default))


def get_setting(key: str, snapshot: dict | None = None):
    """Use a supplied snapshot for consistent UI and launch decisions."""
    default = DEFAULTS[key]
    value = read_config(key, default) if snapshot is None else snapshot.get(key, default)
    if key in ("card_width", "logs_drawer_h"):
        try:
            value = int(value)
        except (ValueError, TypeError, OverflowError):
            return default
        if key == "logs_drawer_h":
            return value or default
        return max(CARD_WIDTH_MIN, min(CARD_WIDTH_MAX, value))
    return value


def browse_dir(fallback=None, *, key="last_browse_dir"):
    """Read the latest picker location, including changes made by other dialogs."""
    with _config_lock:
        profile = _profile_locked()
        folder = profile.get(key)
        if not folder and key == "last_cover_dir":
            folder = profile.get("last_browse_dir")
        return folder or fallback or str(Path.home())


def clean_sgdb_key(value: str) -> str:
    return (value or "").strip().strip('"').strip("'")


def _write_locked(profile: dict):
    global _config_cache
    if profile == _config_cache and CFG_PATH.exists():
        return                      # nothing changed: leave the disk alone
    # Prepare the cache and serialized data before replacing the old file.
    # A failed save must leave both the file and the previous cache usable.
    cached = deepcopy(profile)
    payload = json.dumps(cached, indent=2)
    CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=CFG_PATH.parent, delete=False,
                                         mode="w", encoding="utf-8") as f:
            tmp = Path(f.name)
            f.write(payload)
            # Without this a power cut can leave an empty config.json.
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CFG_PATH)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    _config_cache = cached


def save_config(cfg: dict):
    """Explicit full replacement. Use merge_save_config for ordinary writes."""
    if not isinstance(cfg, dict):
        raise TypeError("Expected a profile dictionary")
    with _config_lock:
        if CFG_PATH.exists() and cfg != _profile_locked():
            from .recovery import snapshot
            snapshot("reset-settings")
        _write_locked(cfg)


def merge_save_config(partial: dict, *, live: dict | None = None) -> dict:
    """Commit only owned keys. Update a shared UI snapshot after success."""
    with _config_lock:
        profile = deepcopy(_profile_locked())
        profile.update(partial)
        _write_locked(profile)
        if live is not None:
            live.update(partial)
        return profile


def merge_config_map(key: str, changes: dict):
    """Merge independent worker updates inside a single map, e.g. umu timestamps."""
    with _config_lock:
        current = _profile_locked().get(key)
        updated = current.copy() if isinstance(current, dict) else {}
        updated.update(changes)
        merge_save_config({key: updated})


def remember_browse_dir(config: dict | None, file_path, *, key="last_browse_dir"):
    merge_save_config({key: str(Path(file_path).parent)}, live=config)


def _validate_prefix_path(path: str):
    """Return (ok, error_message) for the Wine prefixes location.
    Empty is always valid (= NAGO's default folder). A non-empty path must
    either be an existing writable directory, or be creatable — i.e. its
    nearest existing ancestor is a writable directory."""
    if not path:
        return True, ""
    p = Path(os.path.expanduser(path))
    # Relative paths resolve differently in terminal and desktop launches. A leading ~
    # has already been expanded.
    if not p.is_absolute():
        return False, ("That path is relative.\n\nUse an absolute path (starting "
                       "with / or ~) so prefixes land in the same place no matter "
                       "how NAGO is launched.")
    if p.exists():
        if not p.is_dir():
            return False, "That path points to a file, not a folder.\n\nPick a directory for the Wine prefixes."
        if not os.access(p, os.W_OK):
            return False, "That folder isn't writable.\n\nNAGO needs write access to create per-game prefixes there."
        return True, ""
    # Doesn't exist yet — walk up to the nearest existing ancestor.
    ancestor = p.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.exists() or not ancestor.is_dir():
        return False, "That path is invalid — the parent folder doesn't exist."
    if not os.access(ancestor, os.W_OK):
        return False, "NAGO can't create the prefixes folder there — the location isn't writable."
    return True, ""


def prepare_prefix_location(text: str) -> str:
    """Validate before saving and create the chosen folder only on explicit Save."""
    path = text.strip()
    # Resolve a leading shell variable now. Desktop launches may not inherit it.
    if path.startswith("$"):
        path = os.path.expandvars(path)
    ok, error = _validate_prefix_path(path)
    if not ok:
        raise ValueError(error)
    if path:
        # A missing custom root during a later launch can mean an unmounted
        # drive. Launch preparation deliberately refuses to recreate it.
        try:
            Path(os.path.expandvars(os.path.expanduser(path))).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"Couldn't create the prefixes folder:\n\n{exc}") from exc
    return path
