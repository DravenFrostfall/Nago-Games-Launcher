"""Prefix selection, Wine configuration, Winetricks and in-prefix execution."""

import datetime
import os
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QSize, Qt
from PyQt6.QtWidgets import QFileDialog, QMessageBox, QPushButton, QVBoxLayout, QWidget

from ..launch_env import prefix_tool_env, prefix_locale
from ..runners import LaunchAbort, Runner, configured_proton, windows_runner
from ..config import browse_dir, remember_browse_dir
from ..common import _fmt_stamp, _util, PREFIXES_PATH
from ..logs import _NAGOLog, _prefix_run_bridge, _winetricks_bridge
from .. import editor_data
from ..db import db_get_game
from ..gog import proton_supports_winetricks
from ..icons import _ButtonSpinner, ph_icon
from ..widgets_base import NAGOMessageBox
from ..prefix import (
    _norm_prefix_path, derive_prefix_path, get_prefixes_root,
    host_locale_available, is_wine_prefix, PREFIX_ID_SEP,
    prepare_prefix_for_run, resolve_prefix, slugify,
)
from ..threads import _NAGOThread
from ..tools import find_winetricks
from ..saves import resolve_steam_prefix
from ..proton import (
    _COMBO_DETAIL_ROLE, _COMBO_SEP,
)
from ..processes import (
    _nago_entries_running_in_prefix, _prefix_run_exit_status,
    _prefix_run_log_footer, _prefix_run_log_header,
)
from ..wine_reg import _prefix_run_scale, _restore_tool_dpi
from ..run_in_prefix import _RunInPrefixWorker
from ..stores import _classify_exe, scan_install_dir_for_store, steam_appid_from_exe_path
from ..combos import NAGOComboBox, ProtonComboBox
from .. import tooltips as tips


class PrefixTools:
    def _build_prefix_tools(self):
        # ── Proton selector + prefix tool buttons ─────────────────────────
        default_proton = configured_proton(self.game, self.config)

        # Build Winecfg + Winetricks buttons first — passed into ProtonComboBox
        # so they sit inline on the same row as the combo and Rescan button.
        self._winecfg_btn = QPushButton()
        self._winecfg_btn.setIcon(ph_icon("paint-brush", 22))
        self._winecfg_btn.setObjectName("secondary")
        self._winecfg_btn.setToolTip(tips.WINECFG)
        self._winecfg_btn.setFixedSize(36, 36)
        self._winecfg_btn.clicked.connect(self._run_winecfg)

        self._winetricks_btn = QPushButton()
        self._winetricks_btn.setIcon(ph_icon("wrench", 22))
        self._winetricks_btn.setObjectName("secondary")
        self._winetricks_btn.setToolTip(tips.WINETRICKS)
        self._winetricks_btn.setFixedSize(36, 36)
        self._winetricks_btn.clicked.connect(self._run_winetricks)

        self._run_in_prefix_btn = QPushButton()
        self._run_in_prefix_btn.setIcon(ph_icon("file-archive", 22))
        self._run_in_prefix_btn.setObjectName("secondary")
        self._run_in_prefix_btn.setToolTip(tips.RUN_IN_PREFIX)
        self._run_in_prefix_btn.setFixedSize(36, 36)
        self._run_in_prefix_btn.clicked.connect(lambda: self._run_exe_in_prefix())
        if self.game:
            # Edit: the three sit on their own row under the Proton combo, wide
            # enough to carry a label.
            for _b, _bt in ((self._winecfg_btn, "Winecfg"),
                            (self._winetricks_btn, "Winetricks"),
                            (self._run_in_prefix_btn, "Run in prefix")):
                _b.setMinimumSize(0, 40)
                _b.setMaximumSize(16777215, 40)
                _b.setStyleSheet("padding-left: 6px; padding-right: 6px;")
                _b.setText(f"  {_bt}")
            # Labelled buttons use 18 px glyphs (same as _set_prefix_run_button_state
            # and the other labelled buttons) — rendered at 18, not a 22 px
            # glyph scaled down, which blurs.
            for _b, _ic in ((self._winecfg_btn, "paint-brush"),
                            (self._winetricks_btn, "wrench"),
                            (self._run_in_prefix_btn, "file-archive")):
                _b.setIcon(ph_icon(_ic, 18))
                _b.setIconSize(QSize(18, 18))

        # show_wine: Tools only — Add-Tool flow (self._as_tool) or editing an
        # existing tool (stored is_tool=1). The Settings default-Proton picker
        # (separate ProtonComboBox instantiation) never passes this.
        self.proton_selector = ProtonComboBox(
            default_proton,
            extra_buttons=[self._winecfg_btn, self._winetricks_btn, self._run_in_prefix_btn],
            config=self.config,
            compact_rescan=not self.game.get("id"),
            show_wine=(self._as_tool or bool(self.game.get("is_tool"))),
            stacked=True,
        )

        self.proton_selector.setParent(self._park)
        # Re-evaluate Winetricks availability whenever the Proton selection changes —
        # winetricks only works on protonfixes-bundling builds, not plain Valve Proton.
        self.proton_selector.combo.currentIndexChanged.connect(
            lambda: self._sync_winetricks_for_proton()
        )

        # ── Add flow: hide all three prefix tools ─────────────────────────────
        # Winecfg/Winetricks need an initialised prefix that doesn't exist yet,
        # and Run in Prefix is fully superseded here by the Installed / Run
        # installer switch (same _run_exe_in_prefix engine, plus the
        # Scale / Japanese-locale options, installer-vs-game classification and
        # exe auto-fill). Tools and launchers now have the dedicated Tools flow,
        # which was the original reason Run in Prefix lived on this row.
        #
        # HIDE, not disable: these are unavailable for the whole Add flow, not
        # momentarily. A permanently greyed button reads as "try again later"
        # and teaches nothing. The widgets are still constructed and kept alive
        # (build-but-hide) because _run_exe_in_prefix falls back to
        # `self._run_in_prefix_btn` for its running/Stop visual state.
        # _sync_winetricks_for_proton only ever touches setEnabled(), never
        # setVisible(), so it cannot un-hide these behind our back.
        #
        # Edit flow is untouched — that's where prefix maintenance lives
        # (reinstall, repair, winetricks a saved tool's prefix).
        if not self.game.get("id"):
            for _b in (self._winecfg_btn, self._winetricks_btn, self._run_in_prefix_btn):
                _b.setVisible(False)
                _b.setEnabled(False)
        else:
            # Saved game: prefix exists, so apply the Proton-capability gate to winetricks.
            self._sync_winetricks_for_proton()

    # ── Wine Prefix dropdown (Add/Edit Tool) ────────────────────────────────
    # Replaces the install-folder field for tools — a tool has no meaningful
    # "install folder" of its own (nothing reads it; see the Edit-flow's
    # existing hidden-but-round-tripped install_dir field). Lets a tool use
    # its own fresh prefix (default) or share an existing Game's, Tool's, or
    # Steam prefix. Sentinels: "__new__" (default), "__browse__" (opens a
    # folder picker), or a resolved absolute prefix path for an existing row.
    def _build_prefix_dropdown_widget(self) -> QWidget:
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(0, 6, 0, 0)
        v.setSpacing(4)
        # NAGOComboBox: NAGO's established styled combo (custom chevron/divider
        # paint + its own floating popup) — a drop-in QComboBox replacement, so
        # every call below (addItem/insertSeparator/currentData/etc.) is
        # unchanged. Its popup renders separators itself via
        # AccessibleDescriptionRole, so ComboSeparatorDelegate — a plain-
        # QComboBox item delegate — would never even be consulted here.
        self._prefix_combo = NAGOComboBox()
        self._prefix_combo_prev_index = 0
        self._populate_prefix_combo()
        self._prefix_combo.currentIndexChanged.connect(self._on_prefix_combo_changed)
        v.addWidget(self._prefix_combo)
        self._prefix_dropdown_widget = wrap
        self._update_prefix_hint()
        return wrap

    def _populate_prefix_combo(self):
        """Fill the dropdown: New Prefix and Browse for Prefix (the two actions)
        at the top, then NAGO Prefixes (games), Tool Prefixes, Steam Prefixes —
        separators between groups, alphabetical within each. Any browsed/custom
        path lands at the very bottom under its own separator. Pre-selects the
        row's current prefix_path if editing an existing tool that references
        one."""
        combo = self._prefix_combo
        combo.blockSignals(True)
        combo.clear()
        self._prefix_has_custom = False  # no custom (browsed) item added yet
        # Editing an entry that already has its own prefix: say so. "New
        # Prefix" there read as if saving would create another one. Same
        # "__new__" data, so saving behaves exactly as before.
        _own = False
        _g = self.game or {}
        if _g.get("id"):
            _po = _g.get("prefix_owned")
            _own = True if _po is None else bool(int(_po or 0))
        self._prefix_first_is_own = _own
        if _own:
            try:
                _own_name = resolve_prefix(_g, persist=False).name
            except Exception:
                _own_name = ""
            combo.addItem(f"Own Prefix{_COMBO_SEP}{_own_name}" if _own_name else "Own Prefix",
                          userData="__new__")
            if _own_name:
                combo.setItemData(0, _own_name, _COMBO_DETAIL_ROLE)
        else:
            combo.addItem("New Prefix", userData="__new__")
        combo.addItem("Browse for Prefix…", userData="__browse__")
        # path → source row id, for the Add-flow Proton pre-fill (owner lookup
        # without re-resolving prefixes). Only NAGO rows (games + owned tools)
        # are mapped — Steam/browsed entries have no NAGO Proton to inherit.
        self._prefix_row_by_path: dict[str, int] = {}

        my_id = self.game.get("id") if self.game else None
        try:
            rows = editor_data.prefix_candidates()
        except Exception as e:
            _NAGOLog.session(f"[prefix-dropdown] failed to read games: {e}")
            rows = []

        nago_games, tool_rows, steam_rows = [], [], []
        for rid, name, exe_path, gtype, is_tool_flag, prefix_owned_flag in rows:
            if my_id is not None and rid == my_id:
                continue
            if gtype == "steam":
                steam_rows.append((rid, name or "", exe_path or ""))
            elif is_tool_flag:
                # Only list tools that own their prefix. A tool that's itself
                # a reference would resolve to whatever IT points at, so its
                # label would promise one thing and deliver another — skip it
                # here; its actual owner (a game, or another owned tool) is
                # already listed in its own right.
                if prefix_owned_flag:
                    tool_rows.append((rid, name or ""))
            else:
                nago_games.append((rid, name or ""))

        nago_games.sort(key=lambda t: t[1].casefold())
        tool_rows.sort(key=lambda t: t[1].casefold())
        steam_rows.sort(key=lambda t: t[1].casefold())

        def _resolve_row_prefix(rid: int) -> "Path | None":
            try:
                row = db_get_game(rid)
            except Exception:
                return None
            return resolve_prefix(row, persist=False) if row else None

        if nago_games:
            combo.insertSeparator(combo.count())
            for rid, name in nago_games:
                pfx = _resolve_row_prefix(rid)
                if pfx:
                    combo.addItem(name, userData=str(pfx))
                    self._prefix_row_by_path[str(pfx)] = rid
        if tool_rows:
            combo.insertSeparator(combo.count())
            for rid, name in tool_rows:
                pfx = _resolve_row_prefix(rid)
                if pfx:
                    combo.addItem(name, userData=str(pfx))
                    self._prefix_row_by_path[str(pfx)] = rid
        if steam_rows:
            combo.insertSeparator(combo.count())
            for rid, name, appid in steam_rows:
                pfx = resolve_steam_prefix(appid)
                if pfx:
                    label = f"{name} ({appid})" if appid else name
                    combo.addItem(label, userData=str(pfx))

        # Pre-select the current prefix if this tool already references one.
        # NOT validated here — a since-deleted referenced prefix should still
        # show what it pointed at rather than silently vanishing. If it matches
        # a listed row it selects that; otherwise it's surfaced as a bottom
        # "Custom:" item. Both paths go through the same helper the interactive
        # Browse handler uses, so placement stays consistent.
        cur_override = (self.game.get("prefix_path") or "").strip() if self.game else ""
        cur_owned = bool(int(self.game.get("prefix_owned", 1) or 0)) if (
            self.game and self.game.get("prefix_owned") is not None) else True
        if cur_override and not cur_owned:
            idx = self._add_or_select_custom_prefix(cur_override)
            combo.setCurrentIndex(idx)
            self._prefix_combo_prev_index = idx
        else:
            combo.setCurrentIndex(0)
            self._prefix_combo_prev_index = 0
        combo.blockSignals(False)

    def _find_combo_index_by_path(self, path_str: str):
        """Return the index of an existing combo item whose stored path is the
        SAME folder as path_str (resolved — so trailing slashes, symlinks and
        '.' segments don't create phantom duplicates), or None. Skips the
        __new__/__browse__ action sentinels."""
        combo = self._prefix_combo
        try:
            target = Path(path_str).expanduser().resolve()
        except Exception:
            target = None
        for i in range(combo.count()):
            d = combo.itemData(i)
            if not isinstance(d, str) or d in ("__new__", "__browse__"):
                continue
            if d == path_str:
                return i
            if target is not None:
                try:
                    if Path(d).expanduser().resolve() == target:
                        return i
                except Exception:
                    continue
        return None

    def _add_or_select_custom_prefix(self, path_str: str) -> int:
        """If path_str already matches a listed item (any group, or a prior
        custom entry), return that item's index — no duplicate. Otherwise append
        it as a bottom 'Custom:' item under a single separator and return its new
        index. Caller sets currentIndex; signals should already be blocked."""
        existing = self._find_combo_index_by_path(path_str)
        if existing is not None:
            return existing
        combo = self._prefix_combo
        if not getattr(self, "_prefix_has_custom", False):
            combo.insertSeparator(combo.count())
            self._prefix_has_custom = True
        label = f"Custom: {Path(path_str).name or path_str}"
        combo.addItem(label, userData=path_str)
        return combo.count() - 1

    def _on_prefix_combo_changed(self, idx: int):
        data = self._prefix_combo.itemData(idx)
        if data == "__browse__":
            chosen = QFileDialog.getExistingDirectory(
                self, "Select existing Wine prefix folder",
                str(get_prefixes_root()))
            if not chosen:
                self._prefix_combo.blockSignals(True)
                self._prefix_combo.setCurrentIndex(self._prefix_combo_prev_index)
                self._prefix_combo.blockSignals(False)
                self._update_prefix_hint()
                return
            # Soft-validate: catch the common fat-finger (picking the install
            # folder or a parent dir instead of the pfx). Not a hard block —
            # user can override for a legit non-standard layout.
            if not is_wine_prefix(chosen):
                proceed = NAGOMessageBox.question(
                    self, "Doesn't look like a Wine prefix",
                    f"{chosen}\n\nThis folder has no drive_c/ or system.reg, so "
                    f"it's probably not a Wine prefix. Use it anyway?"
                ) == QMessageBox.StandardButton.Yes
                if not proceed:
                    self._prefix_combo.blockSignals(True)
                    self._prefix_combo.setCurrentIndex(self._prefix_combo_prev_index)
                    self._prefix_combo.blockSignals(False)
                    self._update_prefix_hint()
                    return
            # If it's already listed (a game/tool/steam prefix, or a prior
            # custom pick), switch to that item instead of adding a duplicate.
            self._prefix_combo.blockSignals(True)
            new_idx = self._add_or_select_custom_prefix(chosen)
            self._prefix_combo.setCurrentIndex(new_idx)
            self._prefix_combo.blockSignals(False)
            self._prefix_combo_prev_index = new_idx
            self._update_prefix_hint()
            return
        self._prefix_combo_prev_index = idx
        # Add-Tool convenience: selecting an existing NAGO row's prefix
        # pre-fills the Proton selector with the owner's Proton — sensible
        # default, fully editable, no lock, launch path untouched. Add-only
        # (Edit keeps the row's own saved Proton). Skipped when the owner has
        # no explicit Proton (empty = config default; pre-filling would
        # misrepresent it as a pinned GE choice).
        if (self._entity == "tool" and not self.game
                and isinstance(data, str)
                and data in getattr(self, "_prefix_row_by_path", {})):
            try:
                _owner_proton = editor_data.owner_proton(self._prefix_row_by_path[data])
                if _owner_proton:
                    self.proton_selector._set_current(_owner_proton)
            except Exception as _e:
                _NAGOLog.session(f"[prefix-dropdown] proton pre-fill failed: {_e}")
        self._update_prefix_hint()

    def _dialog_prefix_override(self) -> str:
        """The prefix the Tool dropdown currently points at, if it overrides
        the saved/temp one; "" otherwise. Read live, so an unsaved dropdown
        change is honoured by Run in Prefix / Winecfg / Winetricks — they act
        on what the dialog shows, matching what Save will pin.

          • an existing row's or browsed prefix → that path
          • "New Prefix" on an Edit of a tool that currently SHARES a prefix →
            the tool's own canonical path, which is exactly what Save reverts it
            to (see _edit_game)
          • anything else (games, "New Prefix" in Add, an owned tool) → ""
        """
        if self._entity != "tool" or not hasattr(self, "_prefix_combo"):
            return ""
        data = self._prefix_combo.currentData()
        if data in (None, "__browse__"):
            return ""
        if data == "__new__":
            gid = self.game.get("id") if self.game else None
            if gid and self.game.get("prefix_owned") is not None \
                    and not int(self.game.get("prefix_owned") or 0):
                _nm = self.name_input.toPlainText().strip() or self.game.get("name", "")
                return str(derive_prefix_path(_nm, gid))
            return ""
        return str(data)

    def _update_prefix_hint(self):
        """Explain the selection as a tooltip on the combo itself (was an
        always-visible hint label below it — removed to reclaim dialog space)."""
        if not hasattr(self, "_prefix_combo"):
            return
        data = self._prefix_combo.currentData()
        if (data == "__new__" or data is None) and getattr(self, "_prefix_first_is_own", False):
            self._prefix_combo.setToolTip(
                tips.prefix_own(_util))
        elif data == "__new__" or data is None:
            self._prefix_combo.setToolTip(
                tips.prefix_new(_util))
        else:
            self._prefix_combo.setToolTip(
                tips.prefix_shared(_util))

    def _winetricks_supported(self) -> bool:
        """True if the currently selected Proton supports umu's winetricks verb.
        Plain Valve Proton (steamapps/common) does not — see proton_supports_winetricks."""
        try:
            return proton_supports_winetricks(self.proton_selector.selected_path())
        except Exception:
            return True  # never wrongly block on an unexpected error

    def _sync_winetricks_for_proton(self):
        """Enable/disable the Winetricks button based on the selected Proton.

        winetricks needs a protonfixes-bundling build (UMU/GE/CachyOS/EM/etc.); plain
        Valve Proton makes `umu-run winetricks` fail or hang. We only ever ADD a
        Proton-based block on top of the existing prefix-existence gating — we never
        force-enable, so a button disabled because the prefix doesn't exist yet stays
        disabled. Winecfg is untouched: it's a Wine builtin present in every Proton.
        """
        btn = getattr(self, "_winetricks_btn", None)
        if btn is None:
            return
        if self._winetricks_supported():
            # Capable Proton: restore the standard tooltip. Leave enabled-state alone —
            # prefix-existence logic owns that. Only clear a Proton-block tooltip.
            if btn.toolTip().startswith("Winetricks needs"):
                btn.setToolTip(tips.WINETRICKS)
                # If a prefix exists (button would otherwise be usable), re-enable.
                if self.game.get("id") or (self._tmp_prefix_path and self._tmp_prefix_path.exists()):
                    btn.setEnabled(True)
        else:
            btn.setEnabled(False)
            btn.setToolTip(
                tips.WINETRICKS_NEEDS
            )

    def _get_prefix_tool_env(self) -> tuple[dict, Runner | None, str]:
        """Resolve Winecfg and Winetricks against the saved or temporary prefix.

        Pass the top-level prefix. Proton creates its own pfx subdirectory.
        """
        game_id = self.game.get("id")
        _dlg_override = self._dialog_prefix_override()

        if game_id or _dlg_override:
            pfx, _pfx_err = prepare_prefix_for_run(self.game, override=_dlg_override)
            if _pfx_err:
                return {}, None, _pfx_err
        elif self._tmp_prefix_path and self._tmp_prefix_path.exists():
            pfx = str(self._tmp_prefix_path)
        else:
            return {}, None, "Run an executable in the prefix first to create it."

        # Winetricks/Winecfg run under umu's default verb (protonfixes needs
        # it), which waits for the prefix to go idle — with a game running in
        # it the tool never opens and the button spins forever. Say so instead.
        _busy_with = _nago_entries_running_in_prefix(pfx)
        if _busy_with:
            return {}, None, (f"{', '.join(_busy_with)} "
                            f"{'is' if len(_busy_with) == 1 else 'are'} running in this "
                            f"prefix.\n\nClose {'it' if len(_busy_with) == 1 else 'them'} "
                            f"first — Winetricks and Winecfg can't open while the "
                            f"prefix is in use.")

        try:
            runner = windows_runner(self.proton_selector.selected_path(), self.config)
        except LaunchAbort as exc:
            return {}, None, exc.text
        env, _ = prefix_tool_env(runner, pfx, self.env_vars_input.text())
        return env, runner, ""

    def _run_winetricks(self):
        if not self._winetricks_supported():
            NAGOMessageBox.warning(
                self, "Winetricks Not Supported",
                "The selected Proton (plain Valve Proton) doesn't support winetricks "
                "through umu.\n\nSwitch to GE-Proton, UMU-Proton, or another "
                "protonfixes-based build, then try again."
            )
            return
        wt_bin = find_winetricks()
        if not wt_bin:
            NAGOMessageBox.warning(self, "Winetricks Not Found",
                                "winetricks was not found.\n\n"
                                "Install it from Settings → Winetricks, or via your package manager:\n"
                                "  Fedora:        sudo dnf install winetricks\n"
                                "  Arch/Manjaro:  sudo pacman -S winetricks\n"
                                "  Ubuntu/Debian: sudo apt install winetricks")
            return
        env, runner, err = self._get_prefix_tool_env()
        if runner is None:
            NAGOMessageBox.warning(self, "Cannot Run Winetricks", err)
            return

        # Disable button while running
        self._winetricks_btn.setEnabled(False)
        self._winetricks_spinner = _ButtonSpinner(self._winetricks_btn)
        self._winetricks_spinner.start()

        # Write header to Winetricks log
        _ts = _fmt_stamp(datetime.datetime.now())
        for _hl in ["=" * 64, f"WINETRICKS (GUI)  {_ts}", "=" * 64]:
            _NAGOLog.winetricks(_hl)
            _winetricks_bridge.line_ready.emit(_hl)

        # Native Winetricks is a shell script that invokes Wine itself.
        cmd = [wt_bin, "--gui"]
        if runner.kind == "umu":
            cmd.insert(0, runner.binary)

        class _WinetricksGUIWorker(_NAGOThread):
            finished_ok = pyqtSignal()
            failed      = pyqtSignal(str)

            def __init__(self, cmd, env):
                super().__init__()
                self._cmd = cmd
                self._env = env

            def run(self):
                try:
                    proc = subprocess.Popen(
                        self._cmd,
                        env=self._env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        errors="replace",
                    )
                    for line in proc.stdout:
                        stripped = line.rstrip()
                        _NAGOLog.winetricks(stripped)
                        _winetricks_bridge.line_ready.emit(stripped)
                    code = proc.wait()
                    if code:
                        self.failed.emit(f"Winetricks exited with code {code}. See the Proton log.")
                    else:
                        self.finished_ok.emit()
                except Exception as e:
                    self.failed.emit(str(e))

        worker = _WinetricksGUIWorker(cmd, env)

        def _on_done():
            try:
                self._winetricks_spinner.stop()
                self._winetricks_btn.setEnabled(True)
                _footer = f"--- winetricks GUI closed ---"
                _NAGOLog.winetricks(_footer)
                _winetricks_bridge.line_ready.emit(_footer)
            except RuntimeError:
                pass

        def _on_failed(err: str):
            try:
                self._winetricks_spinner.stop()
                self._winetricks_btn.setEnabled(True)
                NAGOMessageBox.warning(self, "Winetricks Error", err)
            except RuntimeError:
                pass

        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.finished.connect(worker.deleteLater)
        if not worker.start_or_fail(_on_failed):
            return
        self._winetricks_worker = worker  # keep reference


    def _run_winecfg(self):
        env, runner, err = self._get_prefix_tool_env()
        if runner is None:
            NAGOMessageBox.warning(self, "Cannot Run Winecfg", err)
            return

        # Spin the button while umu initializes the prefix and winecfg is open.
        # umu-run blocks until winecfg is closed, so we run it in a worker and
        # spin until it exits — giving feedback during the (sometimes slow) first
        # init / Proton download, and showing the tool is active while open.
        self._winecfg_btn.setEnabled(False)
        self._winecfg_spinner = _ButtonSpinner(self._winecfg_btn)
        self._winecfg_spinner.start()

        # Its output goes to Logs › Proton next to Winetricks, between a
        # banner and a closing line. Not read, it fell through to the
        # Terminal tab as unlabelled umu/Proton chatter.
        _ts = _fmt_stamp(datetime.datetime.now())
        for _hl in ["=" * 64, f"WINECFG  {_ts}", "=" * 64]:
            _NAGOLog.winetricks(_hl)
            _winetricks_bridge.line_ready.emit(_hl)

        class _WinecfgWorker(_NAGOThread):
            done = pyqtSignal(str)   # error string, "" on success

            def __init__(self, umu_bin, env):
                super().__init__()
                self._umu_bin = umu_bin
                self._env     = env

            def run(self):
                try:
                    proc = subprocess.Popen(
                        [self._umu_bin, "winecfg"], env=self._env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, errors="replace")
                    for line in proc.stdout:
                        stripped = line.rstrip()
                        _NAGOLog.winetricks(stripped)
                        _winetricks_bridge.line_ready.emit(stripped)
                    code = proc.wait()
                    self.done.emit(f"Winecfg exited with code {code}. See the Proton log." if code else "")
                except Exception as e:
                    self.done.emit(str(e))

        worker = _WinecfgWorker(runner.binary, env)

        def _on_done(err: str):
            _footer = "--- winecfg closed ---" if not err else f"--- winecfg failed: {err} ---"
            _NAGOLog.winetricks(_footer)
            _winetricks_bridge.line_ready.emit(_footer)
            try:
                self._winecfg_spinner.stop()
                self._winecfg_btn.setEnabled(True)
                if err:
                    NAGOMessageBox.warning(self, "Winecfg Error", err)
            except RuntimeError:
                pass  # dialog closed while running

        worker.done.connect(_on_done)
        worker.finished.connect(worker.deleteLater)
        if not worker.start_or_fail(_on_done):
            return
        self._winecfg_worker = worker  # keep a reference so it isn't GC'd mid-run

    def _set_prefix_run_button_state(self, button, running: bool):
        """Toggle a run-in-prefix-style button between idle and running/Stop
        visual state. Shared by the small icon-only _run_in_prefix_btn and the
        labeled exe-card _exe_browse_btn (Install mode, doubling as the old
        Run Installer button) so both can drive the same _run_exe_in_prefix
        engine without duplicating the icon/tooltip/text logic per call site.
        Detects which kind of button it is by whether it currently has text
        (icon-only buttons never do)."""
        if button is getattr(self, "_exe_browse_btn", None):
            self._v2a_lock_for_installer(running)
        _is_labeled = bool(button.text())
        _icon_size = 18 if _is_labeled else 22
        if running:
            button.setIcon(ph_icon("x-circle", _icon_size))
            if _is_labeled:
                button.setText("  Stop")
                button.setToolTip(tips.STOP_INSTALLER)
            else:
                button.setToolTip(tips.STOP_RUN)
        else:
            button.setIcon(ph_icon("file-archive", _icon_size))
            if _is_labeled and button is getattr(self, "_run_in_prefix_btn", None):
                button.setText("  Run in prefix")
                button.setToolTip(
                    tips.RUN_IN_PREFIX)
            elif _is_labeled:
                button.setText("  Run installer")
                button.setToolTip(
                    tips.run_installer(self._noun)
                )
            else:
                button.setToolTip(
                    tips.RUN_IN_PREFIX)

    def _v2a_lock_for_installer(self, running: bool):
        """Add flow: while an installer runs from the exe row, lock what would
        leave Run installer — the Installed / Run installer switch and the
        other runner tabs. Leaving mid-run relabels the Stop button as
        Browse… and the installer's result lands in a mode that no longer
        expects it."""
        if not getattr(self, "_add_v2", False) or not hasattr(self, "_v2a_mode"):
            return
        # A sync call with running=False must not unlock under a live run;
        # only the worker's own done/failed/cancelled handlers end it (they
        # clear _run_in_prefix_worker first).
        _w = getattr(self, "_run_in_prefix_worker", None)
        locked = running or (_w is not None and _w.isRunning())
        # Only the way out greys: the chosen "Run installer" stays readable
        # (a click on the chosen segment changes nothing).
        for _i in range(2):
            _mb = self._v2a_mode.button(_i)
            _off = locked and _i != self._v2a_mode.current()
            _mb.setEnabled(not _off)
            _mb.setCursor(Qt.CursorShape.ArrowCursor if _off
                          else Qt.CursorShape.PointingHandCursor)
        _btn_for = {b.property("runnerValue"): b for b in self._runner_btns}
        for _k, _it in self._v2a_nav.items():
            if _k == "proton":
                continue
            # Unlock back to the tab's own rule: Import stays off when no
            # launcher was found.
            _b = _btn_for.get(_k)
            _it.setEnabled(not locked and (_b is None or _b.isEnabled()))

    @staticmethod
    def _prefix_log_line(msg: str) -> None:
        """One line into the Run in Prefix log tab (buffer + live view)."""
        _NAGOLog.prefix_run(msg)
        _prefix_run_bridge.line_ready.emit(msg)

    def _flip_install_to_browse(self, exe_path: str):
        """Switch the Add-flow Proton card from Install to Browse mode and
        adopt exe_path as the entry's program — the same post-pick plumbing a
        hand-browsed exe gets. Shared by the installer-vs-game classifier
        (confident 'game' verdict) and the unknown-exe soft-gate dialog
        ('Use as Program' choice) so the two paths can't drift."""
        self._proton_install_mode = "browse"
        self._browse_exe_stash = ""  # new path takes over; don't restore old stash
        if self._inst_options_row is not None:
            self._inst_options_row.setVisible(False)
        self._sync_exe_browse_btn_state()
        self._active_exe_input().setText(exe_path)
        # Without this the install_dir field sat empty until the save-time
        # fallback filled it (worked, but looked broken in the UI).
        self._auto_populate_install_dir(exe_path)
        self._scan_exe_for_store(exe_path)

    def _run_exe_in_prefix(self, button=None):
        """
        Pick an arbitrary .exe and run it inside this game's Wine prefix using
        umu + the game's configured Proton version. Useful for installing software
        (e.g. Ubisoft Connect) into the prefix before the game itself is run, and
        reused as-is by the exe card's doubled Browse/Install button (Install
        mode) in the Add flow — same engine, same temp-prefix-then-rename-on-
        save behavior, just a different button driving the visual
        running/idle state via the `button` param.

        Works for both saved games (uses the real game id/name prefix) and
        unsaved Add Game dialogs (creates a NewGame_<timestamp> prefix that is
        renamed to the real slug_id path once the game is saved).

        While a run is in progress, the same button doubles as Stop — clicking
        it calls terminate_now() on the active worker instead of opening the
        file picker again. Only one run-in-prefix operation is ever in flight
        at a time, regardless of which button started it.
        """
        btn = button or self._run_in_prefix_btn
        try:
            _worker_running = (self._run_in_prefix_worker is not None and
                               self._run_in_prefix_worker.isRunning())
        except RuntimeError:
            self._run_in_prefix_worker = None
            _worker_running = False
        if _worker_running:
            self._run_in_prefix_worker.terminate_now()
            return

        # Runner first (before the file picker): umu for Proton, the system
        # wine for System Wine entries. Uses the live selector, so an unsaved
        # runner change is honoured.
        try:
            runner = windows_runner(self.proton_selector.selected_path(), self.config)
        except LaunchAbort as exc:
            NAGOMessageBox.warning(self, exc.title, exc.text)
            return
        umu_bin = runner.binary

        # Pick the exe — resume from last browsed location, fall back to
        # Downloads, then home (matches the exe/GOG browse pattern elsewhere).
        downloads = Path.home() / "Downloads"
        fallback_dir = str(downloads) if downloads.exists() else str(Path.home())
        start_dir = browse_dir(fallback_dir)
        exe_path, _ = QFileDialog.getOpenFileName(
            self, "Select File to Run in Prefix", start_dir,
            "Windows files (*.exe *.msi *.bat *.cmd);;All files (*)"
        )
        if not exe_path:
            return
        remember_browse_dir(self.config, exe_path)

        # ── Installer vs game classification ──────────────────────────────────
        # Only applies in the Add flow (no self.game) when the doubled
        # Browse/Install button is in Install mode. If the selected file looks
        # like a game rather than an installer, silently flip to Browse mode,
        # populate the exe field with the path, and bail out — no prefix run.
        if not self.game and self._exe_browse_is_install_mode():
            # Fast path: if scan_install_dir_for_store already recognises this
            # as a known store install (GOG/Epic), it's definitely a game — no
            # need to run the full heuristic classifier.
            #
            # Extra Steam signal: an exe living under a real steamapps/common
            # library with a matching appmanifest is unconditionally a game (no
            # installer ever sits inside a Steam library claimed by a manifest).
            # This closes the gap where _classify_exe returns 'unknown' for a
            # Steam game whose engine fingerprint isn't in the listed signatures
            # — additive, the heuristic and store fast-path are unchanged.
            _store_result = scan_install_dir_for_store(exe_path)
            if _store_result["store"] or steam_appid_from_exe_path(exe_path):
                _verdict = "game"
            else:
                _verdict = _classify_exe(exe_path)
            if _verdict == "game":
                self._flip_install_to_browse(exe_path)
                return
            if _verdict == "unknown":
                # Soft gate: don't blindly run an unrecognised exe as an
                # installer — a portable tool (MO2, portable launchers) would
                # just execute pointlessly in the tmp prefix, install nothing,
                # and confuse the Stage 3a diff. Confirmed installers (Passes
                # 1-3) and confirmed games never see this dialog.
                _fname = Path(exe_path).name
                _dlg = NAGOMessageBox(
                    "question", "Not an Installer?",
                    f"NAGO couldn't identify  {_fname}  as an installer.\n\n"
                    "It may be a portable app (mod manager, launcher, utility) "
                    "that doesn't need installing.\n\n"
                    "Run it as an installer into the prefix, or use it directly "
                    "as this entry's program?",
                    self,
                    buttons=("Cancel", "Use as Program", "Run as Installer"),
                    default_button="Run as Installer",
                )
                if not _dlg.exec():
                    return  # Esc / closed — treat as Cancel
                _choice = _dlg.result_label()
                if _choice == "Cancel":
                    return
                if _choice == "Use as Program":
                    self._flip_install_to_browse(exe_path)
                    return
                # "Run as Installer" → fall through to the prefix run

        # ── Resolve prefix path ───────────────────────────────────────────────
        game_id   = self.game.get("id")
        # Tool prefix dropdown's current choice (may be unsaved). An explicit
        # existing prefix wins over both the saved one and the Add-flow temp
        # prefix: installing into a temp prefix and then pinning the shared one
        # at save left the tool's exe in an orphaned folder.
        _dlg_override = self._dialog_prefix_override()

        if game_id or _dlg_override:
            # Saved entry, or an explicit prefix chosen in the dropdown —
            # same resolution as the game launch (see prepare_prefix_for_run).
            pfx, _pfx_err = prepare_prefix_for_run(self.game, override=_dlg_override)
            if _pfx_err:
                NAGOMessageBox.warning(self, "Prefix Not Available", _pfx_err)
                return
        else:
            # Unsaved game — reuse existing tmp prefix or create a new one
            if self._tmp_prefix_path and self._tmp_prefix_path.exists():
                pfx = str(self._tmp_prefix_path)
            else:
                ts = int(time.time())
                # Use whatever the user has typed in the name field; fall back to NewGame
                _dlg_name = self.name_input.toPlainText().strip()
                _slug = slugify(_dlg_name) if _dlg_name else f"NewGame_{ts}"
                _root = get_prefixes_root()
                tmp_dir = _root / f"{_slug}{PREFIX_ID_SEP}tmp{ts}"
                # Same rule as prepare_prefix_for_run: only NAGO's own default
                # prefixes folder may be created. A missing custom one is an
                # unmounted drive or a deleted folder — mkdir(parents=True)
                # used to build it on the wrong disk.
                if (not _root.is_dir()
                        and _norm_prefix_path(_root) != _norm_prefix_path(PREFIXES_PATH)):
                    NAGOMessageBox.warning(
                        self, "Prefix Not Available",
                        f"The prefixes folder isn't available:\n{_root}\n\n"
                        f"If it's on another drive, make sure the drive is mounted. "
                        f"NAGO won't create the folder itself — that could put the "
                        f"prefix on the wrong disk.")
                    return
                try:
                    _root.mkdir(parents=True, exist_ok=True)
                    tmp_dir.mkdir(exist_ok=True)
                except OSError as _me:
                    NAGOMessageBox.warning(self, "Prefix Not Available",
                                           f"Couldn't create the prefix folder:\n{tmp_dir}\n\n{_me}")
                    return
                self._tmp_prefix_path = tmp_dir
                pfx = str(tmp_dir)

        # Environment for the runner picked above (umu or system wine).
        proton_arg = runner.proton_arg
        # The game's own folder too (live fields, then saved): an add-on or
        # expansion installer must see the game on its drive. prefix_tool_env.
        _share = []
        try:
            if self.game:
                _share.append(self._current_exe_from_ui())
                _share += [self.game.get("exe_path") or "", self.game.get("install_dir") or ""]
            if getattr(self, "_install_dir_input", None) is not None:
                _share.append(self._install_dir_input.text().strip())
        except Exception:
            pass
        _busy_with = _nago_entries_running_in_prefix(pfx)
        raw_env = self.env_vars_input.text().strip()
        env, _ = prefix_tool_env(runner, pfx, raw_env,
                                 exe=exe_path, also_share=_share, peers=_busy_with)

        # ── Installer options ─────────────────────────────────────────────────
        _inst_jp    = (self._inst_jp_locale_cb is not None and
                       self._inst_jp_locale_cb.isChecked() and
                       self._exe_browse_is_install_mode())
        # Edit → Proton's Japanese locale switch counts too, live (as it is
        # now, saved or not): Run in prefix then starts the exe the way a
        # launch would, e.g. a JP patcher or config tool for that game.
        if getattr(self, "_vn_jp_locale_cb", None) is not None and \
                self._vn_jp_locale_cb.isChecked():
            _inst_jp = True

        _pre_lines: list = []   # logged under this run's banner, below
        if _inst_jp:
            _pre_lines.append("[run-in-prefix] Japanese locale on (LANG=ja_JP.UTF-8)")
            # An explicit installer locale takes precedence over the Env field.
            env.update(prefix_locale(runner))
            if runner.kind == "wine":
                if not host_locale_available("ja_JP.UTF-8"):
                    _pre_lines.append(
                        "[installer] [warn] ja_JP.UTF-8 isn't installed on this system — "
                        "System Wine falls back to your own locale (Fedora: "
                        "sudo dnf install glibc-langpack-ja)")

        # Scale: the global rule (Settings › Wine & Proton) for this run only
        # — see wine_reg._prefix_run_scale. An idle prefix is edited directly
        # (milliseconds); a brand-new or busy one goes through the reg tool ON
        # THE WORKER THREAD before the file starts. Restored by
        # _restore_dpi_log below. A Utility's own exe isn't "the game", so
        # only games pass their exe for the never-scale-the-game check.
        _game_exe = ""
        if self._entity != "tool":
            _game_exe = ((self.exe_input.text().strip()
                          if getattr(self, "exe_input", None) is not None else "")
                         or self.game.get("exe_path") or "")
        _inst_dpi_gen, _worker_dpi, _dpi_note = _prefix_run_scale(
            pfx, exe_path, _game_exe, _busy_with, native_wine=runner.kind == "wine")
        if _dpi_note:
            _pre_lines.append(f"[run-in-prefix] {_dpi_note}")
        # Switch button into Stop mode — stays clickable so a hung installer
        # can be force-terminated (matches the wineserver -k + process-group
        # kill that Force Terminate uses for the main game launch).
        self._set_prefix_run_button_state(btn, running=True)
        self._run_in_prefix_spinner = _ButtonSpinner(btn)
        self._run_in_prefix_spinner.start()

        exe_name = Path(exe_path).name
        # Name used in the log banner — saved games use the real name; an
        # unsaved Add Game dialog uses whatever's typed in the name field
        # (matches the slug used for its tmp prefix dir above).
        _banner_name = self.game.get("name") or self.name_input.toPlainText().strip() or "Unsaved Game"

        # Stage 3a/3b detection (snapshot before, resolve after) is gated to
        # Add-flow + Install-mode (_exe_browse_is_install_mode already
        # requires `not self.game`), so running some other exe in a prefix
        # never hijacks the exe field. Both walks run on the worker thread.
        _detect_install_exe = self._exe_browse_is_install_mode()
        cwd = str(Path(exe_path).parent)
        worker = _RunInPrefixWorker(umu_bin, exe_path, env, cwd,
                                    native_wine=runner.kind == "wine",
                                    pre_dpi=_worker_dpi, pfx=pfx,
                                    detect_install=_detect_install_exe)

        def _restore_dpi_log():
            # Off the UI thread: the restore waits for the prefix to go idle,
            # and its reg-tool fallback takes seconds — this runs from Qt slots.
            if _inst_dpi_gen is not None:
                threading.Thread(
                    target=_restore_tool_dpi,
                    args=(umu_bin, env, "", pfx, _inst_dpi_gen),
                    kwargs={"log_fn": _NAGOLog.prefix_run},
                    daemon=True).start()
                self._prefix_log_line("[run-in-prefix] Scale OFF — restoring Wine LogPixels")

        def _on_done():
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                # For unsaved games, the prefix now exists — unlock Winetricks/Winecfg.
                # Proton comes from the dialog's selector so it's always available.
                if not self.game.get("id") and self._tmp_prefix_path and self._tmp_prefix_path.exists():
                    self._winetricks_btn.setEnabled(True)
                    self._winetricks_btn.setToolTip(tips.WINETRICKS)
                    self._winecfg_btn.setEnabled(True)
                    self._winecfg_btn.setToolTip(tips.WINECFG)
                    # ...but re-apply the Proton gate: winetricks stays off for Valve Proton.
                    self._sync_winetricks_for_proton()
                # Stage 3a: the installer just finished — the worker already
                # worked out what it added; fill in the launch exe
                # (auto-fill if unambiguous, else ask).
                if _detect_install_exe:
                    self._resolve_installed_exe(pfx, worker.pre_exes, worker.pre_uninstall,
                                                result=worker.install_result)
            except RuntimeError:
                pass  # dialog closed while running
            _prefix_run_log_footer(_banner_name, _prefix_run_exit_status(worker.returncode))

        def _on_failed(err: str):
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                NAGOMessageBox.warning(self, "Run in Prefix Failed", f"Failed to run {exe_name}:\n{err}")
            except RuntimeError:
                pass
            _prefix_run_log_footer(_banner_name, f"failed: {err}")

        def _on_cancelled():
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                _NAGOLog.launch(f"[run-in-prefix] {exe_name} force-terminated")
            except RuntimeError:
                pass  # dialog closed while running
            _prefix_run_log_footer(_banner_name, "force-terminated")

        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.cancelled.connect(_on_cancelled)
        # Header before start: the worker's own lines (the DPI step) belong
        # under this run's banner, not above it.
        _NAGOLog.launch(f"[run-in-prefix] {exe_name} → prefix={pfx}  proton={proton_arg}  umu={umu_bin}")
        _prefix_run_log_header(_banner_name, exe_path, pfx, proton_arg, umu_bin, raw_env,
                                share_paths=env.get("STEAM_COMPAT_LIBRARY_PATHS", ""))
        for _ln in _pre_lines:
            self._prefix_log_line(_ln)
        if not worker.start_or_fail(_on_failed):
            return
        self._run_in_prefix_worker = worker  # keep reference
