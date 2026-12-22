"""Validate editor fields, collect the library record and resolve temporary prefixes."""

from dataclasses import dataclass
import html
import json
from pathlib import Path

from PyQt6.QtWidgets import QMessageBox

from ..common import _util, UTIL_NOUN, UTIL_NOUN_PLURAL
from ..logs import _NAGOLog
from .. import editor_data
from ..icons import WINDOWS_EXE_EXTS
from ..widgets_base import NAGOMessageBox
from ..prefix import _norm_prefix_path, _trash_or_delete_path, clean_game_name
from ..prefix_install import verify_pending
from ..prefix_paths import remap_prefix_path
from ..programs import launcher_kind
from ..saves import _find_install_dir
from ..proton import _resolve_game_folder
from ..stores import scan_install_dir_for_store
from .. import game_settings


@dataclass(frozen=True)
class ValidatedEntry:
    name: str
    kind: str
    exe_value: str
    db_game_type: str
    proton_path: str
    store: str


def validate(dialog) -> ValidatedEntry | None:
    name = clean_game_name(dialog.name_input.toPlainText())
    kind = dialog.type_combo.currentData()
    if (not dialog.game and getattr(dialog, "_add_v2", False)
            and dialog._v2a_source() and not dialog._valid_import_selection()):
        NAGOMessageBox.warning(dialog, "Select a Game", "Select an available game from the list.")
        return

    if kind == "steam":
        appid = dialog.steam_combo.currentData() or ""
        if not name or not appid:
            NAGOMessageBox.warning(dialog, "Missing Info",
                                "Please pick a Steam game and provide a name.")
            return
        # We store the appid in exe_path for steam-type entries; launch handles it specially.
        exe_value = appid
    elif kind == "gog":
        if dialog._gog_mode == "browse":
            # Add: a browsed GOG install is shown in the ordinary exe field
            # (gog_exe_input is a hidden stub there), so read what you see
            # — an edit typed into the field after the browse counts.
            exe_value = (dialog.exe_input if not dialog.game
                         else dialog.gog_exe_input).text().strip()
        else:
            gog_data = dialog.gog_combo.currentData() or {}
            exe_value = gog_data.get("exe_path", "")
            if not exe_value and gog_data:
                NAGOMessageBox.warning(
                    dialog, "Executable Not Found",
                    f"NAGO couldn't find {gog_data.get('name') or 'this game'}'s "
                    f"executable in its install folder"
                    + (f":\n{gog_data.get('install_path') or gog_data.get('install_dir')}"
                       if (gog_data.get('install_path') or gog_data.get('install_dir')) else ".")
                    + "\n\nAdd it with Proton \u25b8 Browse and pick the game's .exe instead.")
                return
        if not name or not exe_value:
            NAGOMessageBox.warning(dialog, "Missing Info",
                                "Please pick or browse a GOG game executable and provide a name.")
            return
    else:
        exe_value = dialog._active_exe_input().text().strip()
        if not name or not exe_value:
            NAGOMessageBox.warning(dialog, "Missing Info",
                                "Please fill in name and executable path.")
            return

    # Edit allows a missing executable after confirmation for unmounted drives.
    if kind != "steam" and not Path(exe_value).is_file():
        if Path(exe_value).is_dir():
            _why = "is a folder, not an executable file"
        else:
            _why = "doesn't exist"
        if not dialog.game:
            NAGOMessageBox.warning(
                dialog, "Executable Not Found",
                f"This path {_why}:\n{exe_value}\n\nPick the {dialog._noun}'s "
                f"executable with Browse.")
            return
        if NAGOMessageBox.question(
                dialog, "Executable Not Found",
                f"This path {_why}:\n{exe_value}\n\nSave anyway? (Fine if it's on a "
                f"drive that isn't mounted right now.)") != QMessageBox.StandardButton.Yes:
            return

    # A GOG install with a native Linux build (Heroic platform "linux",
    # Minigalaxy's start.sh, a Lutris "linux" entry, or a browsed Linux
    # binary) is still a GOG game, but it runs natively — saving it as
    # "gog" sent start.sh through umu/Proton, which can't run it. Save it
    # as Native; gog_id is still recorded below for ludusavi matching.
    _gog_native = (kind == "gog"
                   and Path(exe_value).suffix.lower() not in WINDOWS_EXE_EXTS)
    if _gog_native:
        _NAGOLog.session(f"[add-game] '{name}': GOG Linux build — saved as Native")

    db_game_type = "native" if _gog_native else kind
    # Launcher Utility imports ride the GOG import path in the dialog, but
    # only Galaxy's games are GOG games. The rest are Proton games.
    _util_pick = dialog._utility_import() if hasattr(dialog, "_utility_import") else None
    if _util_pick and not _gog_native:
        from ..launcher_import import verify_import
        try:
            verify_import(_util_pick)
        except OSError as exc:
            NAGOMessageBox.warning(dialog, "Import Changed", str(exc))
            return
        db_game_type = _util_pick.get("game_type") or "proton"
    elif (kind == "gog" and not _gog_native and not dialog.game
          and dialog._gog_mode == "import" and dialog._gog_import_source == "lutris"
          and gog_data.get("game_type") != "gog"
          and scan_install_dir_for_store(exe_value)["store"] != "gog"
          and not gog_data.get("gog_id")):
        db_game_type = "proton"
    proton_path = dialog.proton_selector.selected_path() if db_game_type in ("proton", "gog") else ""

    # ── Validate install_dir field (Add Game only) ───────────────────────
    if not dialog.game:
        if ((kind == "gog" and dialog._gog_mode == "browse")
                or kind not in ("steam", "gog")):
            _id_chk = getattr(dialog, "_install_dir_input", None)
        else:
            _id_chk = None
        if _id_chk is not None and _id_chk.isVisibleTo(dialog):
            _id_val = _id_chk.text().strip()
            if not _id_val or not Path(_id_val).is_dir():
                NAGOMessageBox.warning(dialog, "Missing Info",
                                       "Please set a valid game install folder.")
                return

    # ── Duplicate check (Add flow only — editing an existing game is exempt) ──
    if not dialog.game:
        if editor_data.has_executable(exe_value):
            NAGOMessageBox.warning(
                dialog, f"Duplicate {UTIL_NOUN}" if dialog._entity == "tool" else "Duplicate Game",
                f'A {_util if dialog._entity == "tool" else dialog._entity} with the path "{exe_value}" is already in your '
                f'{f"{UTIL_NOUN_PLURAL} list" if dialog._entity == "tool" else "library"}.'
            )
            return

    return ValidatedEntry(name, kind, exe_value, db_game_type, proton_path,
                          "gog" if db_game_type == "gog" else "none")


def _install_directory(dialog, kind: str, exe_value: str) -> str:
    """Preserve edits and use store metadata when importing a game."""
    if kind == "steam":
        return _resolve_game_folder({"game_type": "steam", "exe_path": exe_value})
    if dialog.game:
        field = dialog._active_install_dir_input()
        value = field.text().strip() if field else ""
        return value or _find_install_dir(exe_value)
    if kind == "gog" and dialog._gog_mode != "browse":
        game = dialog.gog_combo.currentData() or {}
        return game.get("install_path") or game.get("install_dir") or _find_install_dir(exe_value)
    field = getattr(dialog, "_install_dir_input", None)
    if not field:
        return _find_install_dir(exe_value)
    if not field.text().strip():
        dialog._auto_populate_install_dir(exe_value)
    return field.text().strip()


def collect(dialog, entry: ValidatedEntry) -> dict:
    name, kind, exe_value = entry.name, entry.kind, entry.exe_value
    db_game_type = entry.db_game_type
    _raw_env = game_settings.clean_game_env(dialog.env_vars_input.text())
    _vn_jp_locale = 1 if (
        (hasattr(dialog, "_vn_jp_locale_cb") and dialog._vn_jp_locale_cb.isChecked())
        or (dialog._inst_jp_locale_cb is not None and dialog._inst_jp_locale_cb.isChecked())
    ) else 0
    _use_wined3d  = 1 if (hasattr(dialog, "_use_wined3d_cb") and
                           dialog._use_wined3d_cb.isChecked()) else 0
    _use_wow64    = 1 if (hasattr(dialog, "_use_wow64_cb") and
                           dialog._use_wow64_cb.isChecked()) else 0
    _no_fsync     = 1 if (hasattr(dialog, "_no_fsync_cb") and
                           dialog._no_fsync_cb.isChecked()) else 0
    _no_ntsync    = 1 if (hasattr(dialog, "_no_ntsync_cb") and
                           dialog._no_ntsync_cb.isChecked()) else 0
    _install_dir = _install_directory(dialog, kind, exe_value)
    _stored_rating = 0.0
    if dialog.game and dialog.game.get("id"):
        try:
            _stored_rating = editor_data.rating(dialog.game["id"])
        except Exception:
            _stored_rating = float(dialog.game.get("rating") or 0)

    choice = dialog._prefix_choice()
    # A game imported from a launcher Utility borrows that Utility's prefix,
    # where the launcher it needs is installed.
    _util_pick = dialog._utility_import() if hasattr(dialog, "_utility_import") else None
    if _util_pick and db_game_type in ("proton", "gog"):
        choice = _util_pick["utility_prefix"]
    imported = (dialog.gog_combo.currentData() or {}) if (
        not dialog.game and kind == "gog" and dialog._gog_mode == "import") else {}
    previous = dialog.game if dialog.game and dialog.game.get("exe_path") == exe_value else {}
    gog_id = (imported.get("gog_id") or scan_install_dir_for_store(exe_value).get("store_id")
              or previous.get("gog_id") or "") if kind != "steam" else ""
    return {
        "_utility_pick": _util_pick,
        "launcher_key": imported.get("launcher_key") or previous.get("launcher_key") or "",
        "name":                name,
        "exe_path":            exe_value,
        "game_type":           db_game_type,
        # is_tool: Edit PRESERVES the entry's stored value (no control in
        # Edit — conversions go through the card context menu). Add derives
        # it from tool mode (dialog opened from the Tools page), still
        # gated on proton at the save boundary as defence in depth.
        "is_tool":             (int(bool(dialog.game.get("is_tool", 0))) if dialog.game
                                else (1 if (kind == "proton" and dialog._as_tool)
                                      else 0)),
        # use_comet: GOG-only. Gated at the save boundary as well as by the
        # checkbox's placement, so switching a saved GOG game to another
        # type can't leave a stale flag behind (same failure the Steam
        # stale-flag cleanup migration exists to undo).
        "use_comet":           (1 if (db_game_type == "gog"
                                      and dialog.use_comet_chk.isChecked())
                                else 0),
        # Known launchers only: a mod manager closed with NAGO could lose work.
        "open_with_nago":      int(bool(dialog.game and dialog.game.get("is_tool")
                                        and dialog._open_with_nago_cb.isChecked()
                                        and launcher_kind(exe_value))),
        # use_nwjs: launch-path override, not a runner. Not cleared on a
        # type change like use_comet/steam_opts above — the checkbox only
        # exists for an entry whose folder has the MV/MZ layout, and
        # _refresh_nwjs_pill unticks it if that stops being true, so a
        # stale 1 can't survive. A stale 1 would be harmless anyway: the
        # launch path re-checks the runtime and falls back to Proton.
        "use_nwjs":            (1 if (hasattr(dialog, "_use_nwjs_cb")
                                      and dialog._use_nwjs_cb.isChecked()) else 0),
        # steam_opts: JSON of the Launch Options generator's controls.
        # Steam-only, and cleared on any other type so switching a Steam
        # entry to Proton can't leave a stale blob behind (same stale-flag
        # failure the Steam cleanup migration exists to undo). Inert either
        # way — nothing but the generator reads this column.
        "steam_opts":          (json.dumps(dialog._steam_opts_state(),
                                           separators=(",", ":"), sort_keys=True)
                                if db_game_type == "steam" else ""),
        "_prefix_dropdown_choice": choice if choice != "__new__" else None,
        "_new_tool_prefix": choice == "__new__" and dialog.game.get("prefix_owned") == 0,
        "_prepared_tool_prefix": getattr(dialog, "_prepared_tool_prefix", None),
        "proton_path":         entry.proton_path,
        "umu_enabled":         1,  # unconditional for Proton
        "umu_gameid":          "",
        "umu_store":           entry.store,
        "launch_args":         dialog.launch_args_input.text().strip(),
        "tool_dpi":            0,   # retired: the global scaling rule replaced it
        "env_vars":            _raw_env,
        "vn_jp_locale":        _vn_jp_locale,
        "use_wined3d":         _use_wined3d,
        "use_wow64":           _use_wow64,
        "legacy_dx":           dialog._legacy_dx_wanted,
        "sdl_input":           int(dialog._sdl_wanted),
        **dialog._display_prefs.saved_fields(db_game_type),
        "no_esync":            0,   # column kept for old databases (db._migrate_esync)
        "no_fsync":            _no_fsync,
        "no_ntsync":           _no_ntsync,
        "legacy_mediaconv":    0,   # column kept for old databases; unused
        "video_decode_mode":   "winegstreamer" if dialog._gstreamer_wanted else "default",
        "pre_launch_cmd":      dialog.pre_launch_input.text().strip(),
        "post_exit_cmd":       dialog.post_exit_input.text().strip(),
        "auto_backup":         1 if (hasattr(dialog, "_bk_auto_cb") and dialog._bk_auto_cb.isChecked()) else 0,
        "use_ludusavi":        (1 if dialog._bk_use_ludusavi_cb.isChecked() else 0) if hasattr(dialog, "_bk_use_ludusavi_cb") else 1,
        "pending_cover_path":  dialog._pending_cover_path,
        "upscale_model":       dialog._upscale_model,
        "upscale_crop":        dialog._upscale_crop,
        "fps_limit":           (dialog._fps_limit_combo.currentData()
                                if hasattr(dialog, "_fps_limit_combo") else 0) or 0,
        # Preserve card edits unless the user changed the rating here.
        "rating":              (getattr(dialog, "_rating_staged", _stored_rating)
                                if getattr(dialog, "_rating_dirty", False)
                                else _stored_rating),
        "store_url":           game_settings.store_url(dialog.store_url_input.text()),
        # Manually edited playtime (right-click on the Playtime stat).
        # Present in the dict ONLY when actually edited this session —
        # its absence tells the save path not to touch playtime at all,
        # so a running game's exit accounting can't be clobbered by a
        # stale dialog value.
        **({"playtime_minutes": dialog._pt_minutes_staged}
           if getattr(dialog, "_playtime_dirty", False) else {}),
        "hdr_monitor":         "*",
        "fsr4_upgrade":        "" if db_game_type == "steam" else (
                               "1" if (hasattr(dialog, "_fsr4_cb") and dialog._fsr4_cb.isChecked())
                               else ""),
        "fsr4_indicator":      0,  # HUD checkbox removed; column retained, always 0
        "optiscaler_dll":      "" if db_game_type == "steam" else (
                               dialog._opti_setting_from_ui()
                               if hasattr(dialog, "_opti_dll_combo") else ""),
        "gog_id": gog_id,
        "tmp_prefix_identity": dialog._tmp_prefix_identity,
        "tmp_prefix_path":     str(dialog._tmp_prefix_path) if dialog._tmp_prefix_path else "",
        "install_dir":         _install_dir,
    }


def trash_temp_prefix(dialog, folder):
    """Report a kept installer folder even when the Add dialog is closing."""
    try:
        if getattr(dialog, "_tmp_prefix_identity", None):
            verify_pending(folder, dialog._tmp_prefix_identity)
        if _trash_or_delete_path(folder) != "failed":
            return
    except OSError as exc:
        _NAGOLog.session(f"[warn] Temporary prefix cleanup failed: {exc}")
    _NAGOLog.session(f"[add-game] temporary prefix kept: {folder}")
    NAGOMessageBox.warning(dialog, "Prefix kept",
                           "NAGO couldn't move this folder to the Trash. "
                           "It remains on disk at<br><br>"
                           f"<code>{html.escape(str(folder))}</code>")


def confirm_prefix(dialog, exe_value: str) -> bool:
    # A dropdown change after installation must not strand the executable.
    _choice = dialog.result_data.get("_prefix_dropdown_choice")
    _tmp = dialog._tmp_prefix_path
    if _tmp and dialog._tmp_prefix_identity:
        try:
            verify_pending(_tmp, dialog._tmp_prefix_identity)
        except OSError as exc:
            NAGOMessageBox.warning(dialog, "Prefix Not Available", str(exc))
            return False
    if (not dialog.game and _choice and _tmp is not None and Path(_tmp).exists()
            and _norm_prefix_path(_tmp) != _norm_prefix_path(_choice)):
        _exe_in_tmp = remap_prefix_path(exe_value, _tmp, _tmp)
        if _exe_in_tmp:
            _box = NAGOMessageBox(
                "warning", "Prefix Mismatch",
                f"This {_util} was installed into a new prefix, but the Wine Prefix "
                f"menu now points at an existing one.<br><br>"
                f"Its executable is inside the new prefix, so it has to keep "
                f"that prefix:<br><code>{_tmp}</code>",
                parent=dialog, buttons=("Cancel", "Use New Prefix"),
                default_button="Use New Prefix")
        else:
            _box = NAGOMessageBox(
                "question", "Which Prefix?",
                f"Something was installed into a new prefix, but the Wine Prefix "
                f"menu now points at an existing one.<br><br>"
                f"<b>New</b>: <code>{_tmp}</code><br>"
                f"<b>Selected</b>: <code>{_choice}</code><br><br>"
                f"Choosing the selected prefix moves the new one to the trash.",
                parent=dialog, buttons=("Cancel", "Use New Prefix", "Use Selected"),
                default_button="Use Selected")
        if not _box.exec() or _box.result_label() == "Cancel":
            return False
        if _box.result_label() == "Use New Prefix":
            dialog.result_data["_prefix_dropdown_choice"] = None
        elif _box.result_label() == "Use Selected" and not _exe_in_tmp:
            # MainWindow performs cleanup only after the new entry commits.
            dialog.result_data["_trash_pending_after_save"] = True
        else:
            return False
    return True
