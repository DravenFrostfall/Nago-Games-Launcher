"""Store imports, executable browsing, installer results and game identification."""

from pathlib import Path

from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QFileDialog, QLabel, QMessageBox

from ..config import (
    browse_dir, get_setting, merge_save_config, read_config, remember_browse_dir,
)
from ..logs import _NAGOLog
from ..icons import WINDOWS_EXE_EXTS
from ..widgets_base import NAGOMessageBox
from ..prefix import _tidy_folder_title, clean_game_name, name_from_path
from ..saves import _find_install_dir
from ..stores import (
    detect_nwjs_engine, find_all_gog_games, find_gog_games_heroic, find_gog_games_lutris,
    find_gog_games_minigalaxy, find_steam_games, nwjs_runtime_ok, scan_install_dir_for_store,
    steam_appid_from_exe_path,
)
from ..install_detect import _install_exe_rank, _InstalledExePicker, compute_install_result
from ..launcher_import import find_launcher_games
from .. import tooltips as tips


class GameSources:
    def _load_source(self, cur):
        # Store detection hint — shown below the exe input when a store marker
        # is found (GOG/Epic).  Shared between Add and Edit flows.
        self._store_hint_lbl = QLabel("")
        self._store_hint_lbl.setObjectName("fieldHint")
        self._store_hint_widget = self._store_hint_lbl
        self._store_hint_widget.setVisible(False)
        self._store_hint_widget.setParent(self._park)

        # Only scan the selected store. Heroic title lookups can contact GOG. Add defers
        # the scan until the user picks an import source.
        if cur == "steam":
            self._populate_steam_games()
        elif cur == "gog":
            self._populate_gog_games()
        if cur == "steam":
            saved_appid = self.game.get("exe_path", "")
            if saved_appid:
                _matched = False
                for i in range(self.steam_combo.count()):
                    if self.steam_combo.itemData(i) == saved_appid:
                        self.steam_combo.setCurrentIndex(i)
                        _matched = True
                        break
                if not _matched:
                    # Heal rows already damaged by the suffix-compounding bug
                    # (the synthetic label leaked into the name via
                    # _on_type_change's DIRECT _on_steam_game_picked call —
                    # signals were blocked, the call wasn't a signal).
                    import re as _re
                    _clean = _re.sub(r"(\s*\(not installed\))+$", "",
                                     self.game.get("name") or "").strip()
                    if _clean and _clean != self.name_input.toPlainText().strip():
                        self.name_input.setPlainText(_clean)
                    # The saved appid is no longer in the installed list
                    # (game uninstalled from Steam). Without this, the combo
                    # silently stayed at index 0: the Edit label showed a
                    # DIFFERENT game, and _save read currentData() — item
                    # 0's appid — silently rewriting this entry onto the
                    # wrong game. A synthetic selected entry fixes both:
                    # label shows the truth, currentData round-trips the
                    # stored appid.
                    self.steam_combo.blockSignals(True)
                    self.steam_combo.addItem(
                        f"{_clean or saved_appid} (not installed)", saved_appid)
                    self.steam_combo.setCurrentIndex(self.steam_combo.count() - 1)
                    self.steam_combo.blockSignals(False)
                    # _on_type_change calls _on_steam_game_picked DIRECTLY
                    # (not via signal) during init — the handler must know
                    # this item is a placeholder, not a user pick, or it
                    # copies the "(not installed)" label into the name field
                    # (which then compounds on every open+save).
                    self._steam_synthetic_appid = saved_appid
            # Edit flow — show label instead of combo; hide rescan
            if self.game and self.game.get("id"):
                name = self.steam_combo.currentText() or saved_appid or "Unknown"
                if saved_appid and getattr(self, "_steam_synthetic_appid", None) == saved_appid:
                    name = f"{name}  —  appid {saved_appid}"
                self._steam_name_lbl.setText(name)
                self.steam_combo.setVisible(False)
                self._steam_name_lbl.setVisible(True)
                self._steam_rescan_btn.setVisible(False)
        elif cur == "gog":
            saved_exe = self.game.get("exe_path", "")
            if saved_exe:
                # Try to find in Heroic/Lutris list first
                _found_in_import = False
                for i in range(self.gog_combo.count()):
                    d = self.gog_combo.itemData(i) or {}
                    if d.get("exe_path") == saved_exe:
                        self.gog_combo.setCurrentIndex(i)
                        _found_in_import = True
                        break
                if not _found_in_import:
                    # Not in Heroic/Lutris — was saved via Browse mode
                    self._set_gog_mode("browse")
                    self.gog_exe_input.setText(saved_exe)
                    # Prime _gog_browse_name so mode switches work correctly.
                    result = scan_install_dir_for_store(saved_exe)
                    self._gog_browse_name = (result["name"] or
                        name_from_path(saved_exe, self.game.get("install_dir") or ""))
                    if result["store"] == "gog":
                        self._set_store_hint("✓ GOG install detected")

        # _src_stack page already set to match `cur` during card construction above.

        # Reset FSR scan guard when exe path changes — harmless no-op in Add flow.
        self.exe_input.editingFinished.connect(self._run_fsr_scan)

    def _populate_steam_games(self):
        self._steam_populated = True
        games = find_steam_games()
        self.steam_combo.blockSignals(True)
        self.steam_combo.clear()
        if not games:
            self.steam_combo.addItem("No Steam games detected", userData="")
            self.steam_hint.setText("No Steam games found.")
        else:
            for g in games:
                label = f"{g['name']}  —  appid {g['appid']}"
                self.steam_combo.addItem(label, userData=g["appid"])
            self.steam_hint.setText(f"Found {len(games)} Steam game{'s' if len(games) != 1 else ''}.")
        self.steam_combo.blockSignals(False)

    def _rescan_steam(self):
        current = self.steam_combo.currentData()
        self._populate_steam_games()
        if current:
            for i in range(self.steam_combo.count()):
                if self.steam_combo.itemData(i) == current:
                    self.steam_combo.setCurrentIndex(i)
                    break

    def _on_steam_game_picked(self, idx: int):
        """When a Steam game is selected, the Game Name field always reflects its title."""
        if idx < 0:
            return
        appid = self.steam_combo.itemData(idx)
        if not appid:
            return
        if appid == getattr(self, "_steam_synthetic_appid", None):
            return  # placeholder for an uninstalled game — never a "pick"
        label = self.steam_combo.itemText(idx)
        # Strip the "  —  appid 12345" suffix to get just the title
        title = label.rsplit("  —  appid", 1)[0].strip()
        if title:
            self._autofill_name(title, force=True)

    def _import_games(self, source, *, local_only=False):
        if source == "heroic":
            return find_gog_games_heroic(local_only=local_only)
        if source == "lutris":
            return find_gog_games_lutris()
        if source == "minigalaxy":
            return find_gog_games_minigalaxy()
        if source and source.startswith("utility:"):
            utility = self._launcher_util(source)
            return find_launcher_games(utility) if utility else []
        return find_all_gog_games()

    def _populate_gog_games(self, source=None, games=None):
        if games is None:
            games = self._import_games(source)
        utility = self._launcher_util(source)
        _src_label = utility["name"] if utility else (source or "").capitalize()
        self.gog_combo.blockSignals(True)
        self.gog_combo.clear()
        if not games:
            self.gog_combo.addItem(
                f"No {_src_label} games detected" if _src_label else "No games detected",
                userData={}
            )
            self.gog_hint.setText(
                f"No {_src_label} games found." if _src_label
                else "No games found. Install via Heroic or Lutris first."
            )
        else:
            for g in games:
                # Not "GOG" — Heroic/Lutris may surface other stores later
                # (Amazon, Epic, etc.), so this stays generic on purpose.
                item_source = g.get("source", "")
                label = f"{g['name']}  —  {item_source}"
                self.gog_combo.addItem(label, userData=g)
            self.gog_hint.setText(
                f"Found {len(games)} {_src_label} game{'s' if len(games) != 1 else ''}."
                if _src_label else
                f"Found {len(games)} game{'s' if len(games) != 1 else ''}."
            )
        self.gog_combo.blockSignals(False)

    def _launcher_util(self, value: str):
        """The launcher Utility an import source value ('utility:<id>') names."""
        return next((u for u in getattr(self, "_launcher_utils", ())
                     if f"utility:{u['id']}" == value), None)

    def _utility_import(self):
        """The picked game when importing from a launcher Utility, else None."""
        if not str(getattr(self, "_gog_import_source", None) or "").startswith("utility:"):
            return None
        data = self.gog_combo.currentData()
        return data if isinstance(data, dict) and data.get("utility_prefix") else None

    def _rescan_gog(self):
        """GOG Rescan button: repopulate list, restore selection.
        _on_gog_game_picked fires via currentIndexChanged when selection is restored,
        handling the umu search — no need to call it explicitly here."""
        current_exe = (self.gog_combo.currentData() or {}).get("exe_path", "")
        self._populate_gog_games(source=getattr(self, "_gog_import_source", None))
        if current_exe:
            for i in range(self.gog_combo.count()):
                d = self.gog_combo.itemData(i) or {}
                if d.get("exe_path") == current_exe:
                    self.gog_combo.setCurrentIndex(i)
                    break
        else:
            # No previous selection — fire search for whatever landed as current
            self._on_gog_game_picked(self.gog_combo.currentIndex())

    def _on_gog_game_picked(self, idx: int):
        """GOG Import: combo item selected → update the name."""
        if idx < 0:
            return
        data = self.gog_combo.itemData(idx)
        if not data or not isinstance(data, dict):
            return
        title = data.get("name", "")
        if title:
            self._autofill_name(title, force=True)

    def _autofill_name(self, text: str, force: bool = False) -> None:
        """Fill the name field with a detected name.

        Add: replaces the field only while it's empty or still holds the last
        name NAGO filled in — a name you typed survives a re-Browse. Edit:
        only an empty field is filled. force=True is for explicit picks (a
        game chosen in the Steam/GOG import list), which always set it."""
        text = clean_game_name(text)
        if not text:
            return
        cur = clean_game_name(self.name_input.toPlainText())
        if not force:
            if self.game and self.game.get("id"):
                if cur:
                    return
            elif cur and cur != self._name_auto:
                return
        if cur != text:
            self.name_input.setPlainText(text)
        self._name_auto = text

    def _active_exe_input(self):
        """Return the shared exe QLineEdit. Kept as a method so all call
        sites are unchanged — exe_input is now a single shared widget in
        both Add and Edit flows (no per-page duplication needed)."""
        return self.exe_input

    def _active_exe_hint(self):
        """Return the shared exe hint QLabel."""
        return self.exe_hint

    def _on_proton_mode_picked(self, mode: str):
        """Browse/Install mode toggle — lives on the exe path card (Add flow,
        Proton runner only). Browse is the existing default (today's
        exe_input flow, untouched); Install repurposes the exe row's Browse
        button to run a Windows installer into this game's prefix instead of
        opening the file picker (see _on_exe_browse_btn_clicked).

        Switching to Install: stashes any existing exe path and clears the
        field — the field is irrelevant while in Install mode and a stale
        path would be confusing.
        Switching to Browse: restores the stashed path so the user doesn't
        lose a path they already picked."""
        _exe = self._active_exe_input()
        if mode == "install":
            # Stash current path and clear the field
            self._browse_exe_stash = _exe.text()
            _exe.setText("")
            _h = self._active_exe_hint()
            _h.setText("")
            _h.setVisible(False)
            self._set_store_hint("")
        elif mode == "browse":
            # Restore stashed path if we have one
            if self._browse_exe_stash:
                _exe.setText(self._browse_exe_stash)
                self._scan_exe_for_store(self._browse_exe_stash)
        self._proton_install_mode = mode
        self._sync_exe_browse_btn_state()

    def _exe_browse_is_install_mode(self) -> bool:
        """True when the exe Browse button is in Install mode — Proton, Add flow only."""
        return bool(
            not self.game
            and getattr(self, "_add_runner_page", 0) == 1   # Proton
            and getattr(self, "_proton_install_mode", "browse") == "install"
        )

    def _resolve_installed_exe(self, pfx, pre_set, pre_uninstall=None, result=None):
        """After an install completes, fill the exe / install folder / name.

        The detection itself is compute_install_result — normally already run
        on the Run-in-Prefix worker thread and passed in as `result`, so the
        folder walks never block the dialog. Without a result it is computed
        here (same answer, just on this thread). Never raises."""
        try:
            if result is None:
                result = compute_install_result(pfx, pre_set, pre_uninstall or set())
            self._apply_install_result(result, pfx)
        except Exception as e:
            _NAGOLog.session(f"[warn] install exe detection failed: {e}")

    def _apply_install_result(self, result: dict, pfx) -> None:
        """UI half of the post-install detection: adopt the exe, or ask."""
        kind = (result or {}).get("kind")
        if kind == "adopt":
            self._adopt_resolved_exe(result["exe"], install_dir=result.get("install_dir", ""),
                                     name=result.get("name", ""))
        elif kind == "pick":
            dlg = _InstalledExePicker(result["cands"], result["all"],
                                      result.get("root") or str(pfx), self,
                                      **({"folder_mode": True} if result.get("folder_mode") else {}))
            if dlg.exec() and dlg.selected:
                self._adopt_resolved_exe(dlg.selected,
                                         install_dir=result.get("install_dir", ""),
                                         name=result.get("name", ""))

    def _adopt_resolved_exe(self, exe: str, install_dir: str = "", name: str = ""):
        """Promote a detected exe to a first-class Browse selection. Writing it
        into exe_input alone is not enough, and worse, gets destroyed:
        - install_dir / store hint only populate on Browse-confirm or
          editingFinished — a programmatic setText fires neither, so Save
          would go out missing the root path;
        - switching to Browse restores _browse_exe_stash, which still holds
          the PRE-install field content — overwriting the resolved exe.
        So: update the stash first, switch modes through the real handler
        (button states, hint visibility, one code path), then run the same
        post-pick plumbing a hand-browsed exe gets.

        install_dir/name: when the registry gave the folder and/or a
        clean title, pass them so the root field uses the installer's own
        InstallLocation (not the _find_install_dir heuristic) and the name
        fills from the manifest — both only when not already set by the user."""
        # Capture the user's typed name BEFORE the plumbing runs.
        # _scan_exe_for_store overwrites new-game names with an exe-stem
        # fallback ("zero.exe" → "Zero"); we can't stop it, so we record the
        # original here and reinstate the right value in _finalize_resolved_name.
        _prev_name = self.name_input.toPlainText().strip()
        self._browse_exe_stash = exe
        self._on_proton_mode_picked("browse")
        self._active_exe_input().setText(exe)
        if install_dir and Path(install_dir).is_dir():
            self._auto_populate_install_dir(exe, override_dir=install_dir)
        else:
            self._auto_populate_install_dir(exe)
        self._scan_exe_for_store(exe)
        self._finalize_resolved_name(_prev_name, name)

    def _finalize_resolved_name(self, prev_name: str, detected: str) -> None:
        """Settle the name field after the exe-set plumbing ran. Priority:
        a name the user typed themselves wins (reinstated if the plumbing's
        exe-stem fallback overwrote it); otherwise the manifest/registry title
        (richer than the exe stem); otherwise leave the fallback in place. Add
        flow only — install mode requires no saved game."""
        prev_name = clean_game_name(prev_name)
        detected = clean_game_name(detected)
        try:
            if prev_name and prev_name != self._name_auto:
                # Typed by you — reinstate it if anything replaced it.
                if clean_game_name(self.name_input.toPlainText()) != prev_name:
                    self.name_input.setPlainText(prev_name)
            elif detected:
                self._autofill_name(detected)
        except Exception:
            pass

    @staticmethod
    def _install_exe_rank(path: str):
        """See the module-level _install_exe_rank."""
        return _install_exe_rank(path)

    def _sync_exe_browse_btn_state(self):
        """Single source of truth for the doubled exe Browse/Install button's
        visual state (text/icon/tooltip) — Proton-only, Add flow. Called from
        both the toggle handler and _on_type_change instead of duplicating
        this logic at each call site, the same lesson learned from the
        tooltip-duplication bug fixed earlier this session."""
        if not hasattr(self, "_exe_browse_btn"):
            return
        _is_install = self._exe_browse_is_install_mode()
        if _is_install:
            self._set_prefix_run_button_state(self._exe_browse_btn, running=False)
        else:
            self._exe_browse_btn.setIcon(QIcon())
            self._exe_browse_btn.setText("Browse…")
            self._exe_browse_btn.setToolTip("")
        _h = self._active_exe_hint()
        _h.setText("")
        _h.setVisible(False)
        if hasattr(self, "_inst_options_row"):
            self._inst_options_row.setVisible(_is_install)
        if hasattr(self, "_install_dir_widget"):
            self._install_dir_widget.setVisible(not _is_install and self._entity != "tool")
        if getattr(self, "_prefix_dropdown_widget", None) is not None:
            self._prefix_dropdown_widget.setVisible(self._entity == "tool")
        if _is_install:
            self._exe_browse_btn.setToolTip(
                tips.run_installer_browse(self._noun)
            )

    def _on_exe_browse_btn_clicked(self):
        """Browse button doubles as the Install trigger when the Browse/
        Install toggle is set to Install — same physical button, different
        action depending on mode. Browse mode (default, and the only
        behavior outside Proton): pick an already-installed exe via the
        existing _browse_exe. Install mode: run a Windows installer into
        this game's prefix via the existing _run_exe_in_prefix engine — same
        button doubles as Stop while a run is in progress (handled inside
        that method; the toggle itself locks for the duration, see
        _set_prefix_run_button_state)."""
        if self._exe_browse_is_install_mode():
            self._run_exe_in_prefix(button=self._exe_browse_btn)
        else:
            self._browse_exe()

    def _remember_import_source(self, val):
        if val and read_config("last_import_source", "") != val:
            try:
                merge_save_config({"last_import_source": val})
            except OSError as e:
                _NAGOLog.session(f"[warn] could not remember import source: {e}")

    def _on_import_source_picked(self, val: str, *, search_games=None):
        """Import sub-picker (Steam/Lutris/Heroic/launcher Utilities) — Add flow only."""
        self._gog_mode = "import"
        for b in self._import_src_btns:
            b.setChecked(b.property("importValue") == val)
        if search_games is None:
            self._remember_import_source(val)
        if hasattr(self, "_row2_stack"):
            self._row2_stack.setCurrentIndex(1 if val == "steam" else 2)
        # Do not carry a launcher's borrowed runner into another store.
        if hasattr(self, "_before_launcher_proton"):
            self.proton_selector._set_current(self._before_launcher_proton)
            del self._before_launcher_proton
        if val == "steam":
            self._gog_import_source = None
            # Lazy: the Steam list is first read here (see _build). Kept on
            # later picks so switching sources doesn't lose the selection.
            if not getattr(self, "_steam_populated", False):
                self.steam_combo.blockSignals(True)
                self._populate_steam_games()
                self.steam_combo.blockSignals(False)
            self.type_combo.setCurrentIndex(3)
            # If already on Steam (type_combo stays at 3), force name refresh.
            if self.type_combo.currentIndex() == 3:
                self._on_steam_game_picked(self.steam_combo.currentIndex())
        else:
            self._gog_import_source = val
            # Populate BEFORE setting type_combo so the combo has games when
            # _on_type_change fires _on_gog_game_picked.
            self._populate_gog_games(source=val, games=search_games)
            # A launcher's games run on the launcher's Proton by default.
            _u = self._launcher_util(val)
            if _u and _u.get("proton_path"):
                try:
                    from ..proton import starting_proton
                    self._before_launcher_proton = self.proton_selector.selected_path()
                    self.proton_selector._set_current(starting_proton(_u["proton_path"], self.config))
                except Exception as e:
                    _NAGOLog.session(f"[warn] launcher import: Proton pre-fill failed: {e}")
            self.type_combo.setCurrentIndex(2)
            # If type_combo was already on index 2 (switching Heroic↔Lutris),
            # setCurrentIndex is a no-op and _on_type_change never fires —
            # force name population from whatever landed at index 0.
            if self.type_combo.currentIndex() == 2:
                self._on_gog_game_picked(self.gog_combo.currentIndex())

    def _set_gog_mode(self, mode: str):
        """Switch GOG card between Import (Heroic/Lutris) and Browse (manual path) modes."""
        self._gog_mode = mode
        is_import = mode == "import"
        if self._gog_stack is not None:
            self._gog_stack.setCurrentIndex(0 if is_import else 1)
        if is_import:
            # The header stays visible in Import mode. Clear the Browse result.
            self._set_store_hint("")

        # Swap signals — only the active page is wired.
        # connect()/disconnect() are gated on self._gog_picked_connected because
        # PyQt6 silently allows duplicate connects (no TypeError), which would make
        # _on_gog_game_picked fire more than once per selection.
        # gog_exe_input.editingFinished is intentionally NOT connected — detection
        # runs on Browse button click only, never on focus-loss from manual typing.
        if is_import:
            try:
                self.gog_exe_input.editingFinished.disconnect(self._on_gog_browse_editingfinished)
            except (TypeError, RuntimeError, AttributeError):
                pass
            if not self._gog_picked_connected:
                self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
                self._gog_picked_connected = True
        else:
            if self._gog_picked_connected:
                try:
                    self.gog_combo.currentIndexChanged.disconnect(self._on_gog_game_picked)
                except (TypeError, RuntimeError):
                    pass
                self._gog_picked_connected = False

        # The DLL hint follows whichever field now holds the exe.
        if getattr(self, "_gog_dll_rescan", None) is not None:
            self._gog_dll_rescan()

        # Fill the name for the now-active mode.
        if is_import:
            idx = self.gog_combo.currentIndex()
            data = self.gog_combo.itemData(idx) if idx >= 0 else None
            self._autofill_name(data.get("name", "") if isinstance(data, dict) else "",
                                force=True)
        else:
            self._autofill_name(getattr(self, "_gog_browse_name", ""))

    def _auto_populate_install_dir(self, exe_path: str, override_dir: str = "") -> None:
        """Auto-populate the install_dir field after an exe is set.
        Uses _find_install_dir (GOG/Epic breadcrumb walk, falls back to
        exe.parent).  Called on Browse confirm and editingFinished.
        Silently skips if the exe doesn't exist or no field is present
        (Edit Game Steam, GOG import).
        Add and Edit both use the shared _install_dir_input for every kind.

        override_dir: a registry InstallLocation the installer
        recorded itself — ground truth, used verbatim instead of the heuristic
        walk when it's a real directory."""
        if not exe_path or not Path(exe_path).is_file():
            return
        if override_dir and Path(override_dir).is_dir():
            detected = str(override_dir)
        else:
            detected = _find_install_dir(exe_path)
        inp = getattr(self, "_install_dir_input", None)
        if inp is not None:
            inp.setText(detected)

    def _active_install_dir_input(self):
        """The install-folder input — the shared _install_dir_input in both
        Add and Edit for every runner kind."""
        return getattr(self, "_install_dir_input", None)

    def _browse_install_dir(self) -> None:
        """Folder picker for the install_dir field (both Native/Proton and
        GOG browse).  Uses QFileDialog.getExistingDirectory.
        Add Game always uses _install_dir_input; Edit Game picks by kind."""
        inp = getattr(self, "_install_dir_input", None)
        if inp is None:
            return
        # Start where the field points; a dead/empty field falls back to the
        # exe's directory (per request), then last_browse_dir.
        start = inp.text().strip()
        if not (start and Path(start).is_dir()):
            _exe = ""
            try:
                _exe = self._active_exe_input().text().strip()
            except Exception:
                pass
            if _exe and Path(_exe).is_file():
                start = str(Path(_exe).parent)
            else:
                start = browse_dir()
        folder = QFileDialog.getExistingDirectory(self, "Select Install Folder", start)
        if folder:
            inp.setText(folder)

    def _browse_gog_exe(self):
        """GOG Browse button: pick file → run path scan immediately.
        Starts at the current gog exe's directory when valid."""
        _cur = self.gog_exe_input.text().strip()
        if _cur and Path(_cur).is_file():
            start_dir = str(Path(_cur).parent)
        else:
            _root_inp = getattr(self, "_install_dir_input", None)
            _root = _root_inp.text().strip() if _root_inp else ""
            if _root and Path(_root).is_dir():
                start_dir = _root
            else:
                start_dir = browse_dir()
        path, _ = QFileDialog.getOpenFileName(self, "Select GOG Executable", start_dir)
        if not path:
            return
        remember_browse_dir(self.config, path)
        self.gog_exe_input.setText(path)
        self._on_gog_browse_path_changed(path)

    def _on_gog_browse_path_changed(self, path: str):
        """GOG Browse: path entered → scan for GOG markers, update name, trigger
        umu search. _gog_browse_hint now mirrors exe_hint's own found/not-found
        convention (always shown, per-field); the 'which store did we detect'
        message moved to the card header's _store_hint_widget — the single
        place that now reports a detected store regardless of which Browse
        field triggered it or whether the runner type ends up switching (see
        _scan_exe_for_store, which reaches this same function when GOG markers
        are found while browsing under Proton)."""
        self._auto_populate_install_dir(path)
        if not path:
            self._gog_browse_name = ""
            self._set_store_hint("")
            return
        result = scan_install_dir_for_store(path)
        _guess = result["name"] or name_from_path(path, _find_install_dir(path))
        self._autofill_name(_guess)
        self._gog_browse_name = _guess
        self._set_store_hint("✓ GOG install detected" if result["store"] == "gog" else "")


    def _browse_exe(self):
        """Proton Browse button: pick exe → switch runner by file type → scan
        store markers → fire umu search. Starts where the current exe field
        points (its parent dir) so Edit re-browses open at the game, falling
        back to last_browse_dir only when the field is empty/dead."""
        # Three-step anchor: the exe file itself -> the root folder field ->
        # last_browse_dir. Step 2 covers the renamed-exe case (game update
        # renamed the binary: file dead, folder alive in the root field).
        start_dir = ""
        _cur_exe = self._active_exe_input().text().strip()
        if _cur_exe and Path(_cur_exe).is_file():
            start_dir = str(Path(_cur_exe).parent)
        if not start_dir:
            _root_inp = self._active_install_dir_input()
            _root = _root_inp.text().strip() if _root_inp else ""
            if _root and Path(_root).is_dir():
                start_dir = _root
        if not start_dir:
            start_dir = browse_dir()
        path, _ = QFileDialog.getOpenFileName(self, "Select Executable", start_dir)
        if not path:
            return
        remember_browse_dir(self.config, path)
        self._active_exe_input().setText(path)

        # Auto-switch runner based on file type, BEFORE scanning for store
        # markers below:
        # non-.exe (sh, py, no extension) → Native
        # .exe while currently Native → Proton
        # Order matters — a runner switch fires _on_type_change, which clears
        # the detected-store hint on every switch (so a stale hint from a
        # PREVIOUS browse can't linger). Switching first means that clear
        # happens before this browse's own hint gets set below, not after —
        # otherwise a GOG/Epic install found while starting from Native had
        # its own fresh hint wiped out immediately by its own switch to Proton.
        suffix = Path(path).suffix.lower()
        if self._as_tool:
            pass  # runner locked to Proton in tool mode — no suffix auto-switch
        # WINDOWS_EXE_EXTS, not a bare ".exe" compare: .lnk is GOG's own launch
        # target (see _gog_resolve_exe step 3, which returns the shortcut), and
        # .bat/.cmd/.com turn up in older and modded installs. With an .exe-only
        # test all of those took the native branch — so a Windows file was typed
        # "native" and exec'd directly, and for a GOG install the store scan then
        # flipped type_combo to "gog" with signals blocked, leaving the pill
        # showing Native while the DB stored gog. Same set is used by the store
        # gate in _scan_exe_for_store so the two can't disagree about what
        # "Windows" means.
        # NOTE: correct classification is not the same as a successful launch —
        # wine runs .bat/.cmd via cmd.exe, but a .lnk needs `start` rather than
        # being exec'd directly, and .msi needs msiexec. Those are launch-path
        # concerns; this only decides which runner the entry is filed under.
        elif suffix not in WINDOWS_EXE_EXTS and hasattr(self, "_runner_btns"):
            for _b in self._runner_btns:
                if _b.property("runnerValue") == "native":
                    _b.setChecked(True)
                    break
        elif suffix in WINDOWS_EXE_EXTS and hasattr(self, "_runner_btns"):
            current_runner = next(
                (_b.property("runnerValue") for _b in self._runner_btns if _b.isChecked()), None
            )
            if current_runner == "native":
                for _b in self._runner_btns:
                    if _b.property("runnerValue") == "proton":
                        _b.setChecked(True)
                        break

        # Store scan: name, GOG/Epic detection, and the Steam-library takeover.
        # If the scan detected a Steam-library game and took over (switched to
        # the Steam importer), stop here — the rest of this method is Proton/
        # Native follow-up (umu search) that doesn't apply to a Steam game.
        # This call had gone missing: Browse filled no name and detected no
        # store at all — only Install mode and the mode switch still scanned.
        if self._scan_exe_for_store(path):
            return
        # ── NW.js native offer ────────────────────────────────────────────────
        # Runs AFTER the store scan so a GOG RPG Maker game still gets its
        # store hint and gog_id, and only for a Windows binary — a file already
        # heading for the Native runner needs no offer. Add-only (not self.game)
        # so editing an entry never re-prompts and silently rewrites the exe the
        # user set. Tool mode is excluded: tools are locked to Proton.
        #
        # Declining leaves everything exactly as the suffix logic set it, so
        # "No" costs nothing and the entry stays a normal Proton game.
        if (not self.game and not self._as_tool
                and suffix in WINDOWS_EXE_EXTS
                and detect_nwjs_engine(path)):
            _nw_bin = (get_setting("nwjs_path", self.config) or "").strip()
            _engine = detect_nwjs_engine(path).upper()
            # Name from the containing folder, on DETECTION rather than on
            # accept: the folder name is the title in practice for RPG Maker
            # releases whichever way the prompt is answered, and nothing else
            # fills this field for a non-store game — the store scan is the
            # only autofill NAGO has, and an itch or scene release has no
            # breadcrumb. Only when empty, so typing always wins.
            _nw_guess = _tidy_folder_title(Path(path).parent.name)
            if _nw_guess:
                self._autofill_name(_nw_guess)
            if not _nw_bin or not Path(_nw_bin).is_file():
                # Named rather than silently skipped: the whole point is that
                # the user may not know this game CAN run natively.
                self._set_store_hint(f"RPG Maker {_engine} (NW.js) — set an NW.js "
                                     f"runtime in Settings \u25b8 Tools to run it natively")
            elif NAGOMessageBox.question(
                    self, "Run natively?",
                    f"This looks like an RPG Maker {_engine} game built on NW.js.\n\n"
                    f"NAGO can run it natively with your NW.js runtime instead of "
                    f"through Proton \u2014 faster, and with no Wine prefix.\n\n"
                    f"Roughly one game in five fails this way on case-sensitive "
                    f"asset paths; if it does, switch the entry back to Proton.\n\n"
                    f"Run natively via NW.js?"
                ) == QMessageBox.StandardButton.Yes:
                # Sets the flag ONLY. Earlier builds rewrote exe_path to the
                # runtime and launch_args to the game directory; that made every
                # NW.js entry share one exe_path (so the second one was rejected
                # as a duplicate), pointed the install-dir walk and ludusavi's
                # library root at the NW.js folder, and left launch_args no
                # longer the user's. The flag leaves every field as the user set
                # it and changes only what happens at launch.
                # The runner stays PROTON. An earlier build switched it to
                # Native on accept; that was wrong in three ways — Edit has no
                # runner picker at all (only a static badge), so the switch
                # silently did nothing there; a Native entry loses the
                # Proton page, the prefix and the Proton right-click
                # actions that the NW.js fallback needs; and it put a Windows
                # .exe on a Native runner, which is the exact combination that
                # produced Exec format error. The entry is a Proton game whose
                # launch is redirected, not a different kind of entry.
                if hasattr(self, "_use_nwjs_cb"):
                    self._use_nwjs_cb.setChecked(True)
                self._set_store_hint(f"\u2713 RPG Maker {_engine} \u2014 will run via NW.js")
                self._refresh_nwjs_pill()

        self._auto_populate_install_dir(path)
        self._run_fsr_scan()

    def _clear_exe_browse_field(self):
        """Clear the manual exe Browse field (and its found/not-found hint
        and any detected-store hint) on a genuine manual runner-picker
        click — see the .clicked connection in the runner button loop for
        why this is wired to clicked rather than toggled. Deliberately does
        NOT touch name_input: a name you already typed shouldn't vanish
        just because you're reconsidering the runner."""
        if hasattr(self, "exe_input"):
            self._active_exe_input().setText("")
        _h = self._active_exe_hint()
        _h.setText("")
        _h.setVisible(False)
        self._set_store_hint("")


    def _set_store_hint(self, text: str):
        """Single source of truth for the exe-card header's 'detected store'
        hint (e.g. 'Epic Games Store install detected', '✓ GOG install
        detected') — shared by every Browse-triggered detection path
        (Proton/Native exe browse via _scan_exe_for_store, and GOG's own
        Browse field via _on_gog_browse_path_changed) instead of each one
        toggling visibility/text on its own label in a different part of
        the card. Empty text hides the row."""
        if not hasattr(self, "_store_hint_widget"):
            return
        self._store_hint_lbl.setText(text)
        self._store_hint_widget.setVisible(bool(text))

    def _refresh_nwjs_pill(self):
        """Show the NW.js pill when THIS entry is actually wired to run through
        NW.js, and hide it otherwise.

        Derived from the live fields rather than a stored column. The three
        conditions together are what "set up for NW.js" means:
          • runner is Native (NW.js entries always are)
          • the first launch-arg token resolves to a directory
          • that directory has the MV (www/) or MZ (js/+data/) layout

        Deriving has one failure mode — hand-edit launch_args into something
        unparseable and the pill goes quiet — and that is the cheaper error
        for a label that changes nothing. A stored column would instead keep
        asserting "NW.js" after the entry was repointed somewhere else, which
        is a label that lies rather than one that abstains. Nothing launches
        differently either way.

        shlex.split so a game directory containing spaces — normal for RPG
        Maker titles — parses as one token, matching how the launch path
        itself tokenizes the field.
        """
        if not hasattr(self, "_nwjs_pill"):
            return
        _engine = ""
        try:
            _exe = self._active_exe_input().text().strip() if hasattr(self, "exe_input") else ""
            if not _exe and self.game:
                _exe = (self.game.get("exe_path") or "").strip()
            _engine = detect_nwjs_engine(_exe) if _exe else ""
            # The checkbox only exists for a game the override can apply to.
            if hasattr(self, "_use_nwjs_cb"):
                self._use_nwjs_cb.setVisible(bool(_engine))
                # Untick only when we POSITIVELY know this is not an NW.js
                # game — a non-empty exe that fails detection. An empty exe
                # means "unknown", not "no", and unticking on it would undo a
                # tick the prompt just made.
                if _exe and not _engine:
                    self._use_nwjs_cb.setChecked(False)
            # Pill reflects what will ACTUALLY run: flag ticked AND a usable
            # runtime. A ticked flag with no runtime falls back to Proton at
            # launch, so showing NW.js there would be a lie.
            if not (hasattr(self, "_use_nwjs_cb") and self._use_nwjs_cb.isChecked()
                    and nwjs_runtime_ok((get_setting("nwjs_path") or "").strip())):
                _engine = ""
        except Exception:
            _engine = ""
        # Add flow only: Edit shows this as the runner badge instead (built in
        # _build from the saved row), so a second chip there would be the same
        # fact twice.
        # Edit badge tracks the same condition, live. self.game is the Edit
        # flow; the Add flow has no badge and uses the pill below instead.
        if getattr(self, "_nwjs_edit_badge", None) is not None:
            self._nwjs_edit_badge.setVisible(bool(_engine))
        if _engine:
            self._nwjs_pill.setToolTip(
                tips.nwjs_pill(_engine.upper()))
        self._nwjs_pill.setVisible(bool(_engine) and not self.game)

    def _scan_exe_for_store(self, path: str):
        """Scan the install directory for store markers; auto-fill name and store."""
        # Add-only: surface found/not-found feedback in exe_hint, mirroring
        # steam_hint/gog_hint's "Found N games" wording. exe_hint only exists
        # when self.game is falsy (Add flow), so this is a no-op in Edit.
        result = scan_install_dir_for_store(path)

        # A previous Browse in this dialog may have silently flipped the entry
        # to "gog" (see below). If THIS file isn't a GOG install, flip it back
        # to the runner the pills show — otherwise Save kept "gog" and the
        # earlier file's path.
        if (not self.game and self.type_combo.currentData() == "gog"
                and getattr(self, "_gog_mode", "import") == "browse"
                and not (result["store"] == "gog"
                         and Path(path).suffix.lower() in WINDOWS_EXE_EXTS)):
            _pill = next((b.property("runnerValue") for b in self._runner_btns
                          if b.isChecked()), "proton")
            self.type_combo.blockSignals(True)
            self.type_combo.setCurrentIndex(0 if _pill == "native" else 1)
            self.type_combo.blockSignals(False)
            self._gog_mode = "import"
            self.gog_exe_input.setText("")

        # ── Steam library detection (Add flow only) ───────────────────────────
        # Steam leaves no breadcrumb in the game folder, so scan_install_dir_for_store
        # can't see it. Instead, resolve the owning appid from the steamapps/common
        # path + appmanifest. If the path is under a real Steam library AND the appid
        # is present in the user's scanned Steam list (the combo), switch to the Steam
        # importer and select that entry — a legit Steam game can only launch through
        # Steam, so running its raw exe via Proton would just bounce through Steam
        # anyway. If the appid isn't in the combo (pirated / manually-dropped copy not
        # in the real library), fall through to normal Proton handling.
        # Tool mode: never take over the dialog with the Steam importer — a
        # tool is Proton-only by definition, and the takeover would change
        # db_game_type to "steam", failing the is_tool proton gate at save
        # and silently landing the "tool" in the Library as a game.
        if not self.game and hasattr(self, "steam_combo") and not self._as_tool:
            _steam_appid = steam_appid_from_exe_path(path)
            if _steam_appid:
                # Refresh the combo from disk before comparing, so a game the
                # user installed after opening this dialog isn't missed. The
                # combo populate just reads the (tiny) .acf manifests, so the
                # cost is negligible. blockSignals avoids _on_steam_game_picked
                # firing mid-refresh and clobbering the name field.
                self.steam_combo.blockSignals(True)
                self._populate_steam_games()
                self.steam_combo.blockSignals(False)
                _match_idx = -1
                for i in range(self.steam_combo.count()):
                    if self.steam_combo.itemData(i) == _steam_appid:
                        _match_idx = i
                        break
                if _match_idx >= 0:
                    # Legit installed Steam game — switch to Steam importer + select it.
                    # The visible runner pills (Native/Proton/Import) are a separate
                    # button set from type_combo and the import sub-picker; they only
                    # restyle/switch when their own handler fires. So we drive the
                    # Import runner button directly (setChecked → its toggled handler
                    # does the full switch: runner page → Import,
                    # and calls _on_import_source_picked with the first sub-source).
                    # Then we force the Steam sub-source specifically and select the
                    # matching combo entry.
                    self._set_store_hint("")
                    _import_btn = next(
                        (_b for _b in getattr(self, "_runner_btns", [])
                         if _b.property("runnerValue") == "import"), None
                    )
                    if _import_btn is not None and _import_btn.isEnabled():
                        if _import_btn.isChecked():
                            # Already on Import — handler won't re-fire; switch
                            # sub-source manually.
                            self._on_import_source_picked("steam")
                        else:
                            _import_btn.setChecked(True)   # fires handler → import UI
                            self._on_import_source_picked("steam")  # force Steam sub-source
                    else:
                        # Import runner unavailable (Steam client not detected) —
                        # fall back to the combo/type_combo path so the entry is
                        # still selected even if the pills can't switch.
                        self._on_import_source_picked("steam")
                    self.steam_combo.setCurrentIndex(_match_idx)
                    self._on_steam_game_picked(_match_idx)
                    if getattr(self, "_add_v2", False):
                        self._v2a_search.blockSignals(True)
                        self._v2a_search.clear()
                        self._v2a_search.blockSignals(False)
                        self._v2a_after_source()
                    return True   # Steam takeover — caller should not run Proton follow-up
                # appid resolved but not in the user's library — Proton fallback.

        # Auto-fill name. Add: a re-Browse updates a name NAGO filled in, but
        # never one you typed. Edit: only an empty field is filled.
        # Store title first, then the install folder's name, then the exe's
        # (see name_from_path). _autofill_name never replaces a name you typed.
        self._autofill_name(result["name"] or name_from_path(path, _find_install_dir(path)))

        if result["store"] == "gog":
            # Store GOG as its own game type. Block signals so browsing an executable
            # leaves the visible runner picker unchanged. Keep the GOG fields in sync
            # because _save reads them for this type.
            # Tool mode keeps the hint but never flips the type — kind must
            # stay "proton" or the is_tool gate fails at save and the tool
            # lands in the Library as a GOG game.
            #
            # WINDOWS_EXE_EXTS gate: the goggame breadcrumb says which STORE,
            # not which RUNTIME. GOG ships native Linux builds carrying the
            # same file, so flipping on the breadcrumb alone classed a Linux
            # binary as "gog" -> _is_proton_runtime -> launched under umu and
            # failed. Worse, this flip runs with signals blocked so the runner
            # pill kept showing "Native" while the DB stored "gog" — the UI
            # disagreed with the saved value and gave no sign of it.
            # _on_exe_picked has already set the pill from the same suffix a
            # few lines earlier; this check just stops that decision being
            # silently overwritten. The store hint below still fires either
            # way, and gog_id is still captured at save (see _save) so a
            # native GOG game keeps ludusavi --gog-id matching.
            if (not self.game and not self._as_tool
                    and Path(path).suffix.lower() in WINDOWS_EXE_EXTS):
                self.type_combo.blockSignals(True)
                self.type_combo.setCurrentIndex(2)  # gog
                self.type_combo.blockSignals(False)
                self._gog_mode = "browse"
                self.gog_exe_input.setText(path)
                self._gog_browse_name = result["name"] or name_from_path(path, _find_install_dir(path))
            self._set_store_hint("✓ GOG install detected")
        elif result["store"] == "egs":
            # Epic: stay on Proton
            self._set_store_hint("Epic Games Store install detected")
        else:
            # Clear the store hint when the next executable has no detected store.
            self._set_store_hint("")
