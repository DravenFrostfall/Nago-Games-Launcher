"""Add/Edit window lifecycle, control initialization and save coordination."""

import datetime
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, Qt, QTimer
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from .common import _util, UTIL_NOUN
from .logs import _NAGOLog
from .icons import ph_icon
from .widgets_base import _NAGODialog, NAGOMessageBox
from .prefix import _trash_or_delete_path
from .combos import NAGOComboBox
from .game_editor import saving
from .game_editor.environment import build_launch_fields
from .game_editor.add import AddGameLayout
from .game_editor.edit import EditGameLayout
from .game_editor.steam import SteamControls
from .game_editor.artwork import GameArtwork
from .game_editor.backups import GameBackups
from .game_editor.sources import GameSources
from .game_editor.prefix_tools import PrefixTools
from .game_editor.graphics import GameGraphics
from .game_editor.general import GameControls


class GameDialog(
    AddGameLayout, EditGameLayout, SteamControls, GameArtwork, GameBackups,
    GameSources, PrefixTools, GameGraphics, GameControls, _NAGODialog,
):
    # Shader cache size measured off the UI thread (bytes, -1 = none).
    _sc_size_ready = pyqtSignal(int)

    def __init__(self, config: dict, game: dict = None, parent=None,
                 as_tool: bool = False):
        super().__init__(parent)
        self.config = config
        self.game   = game or {}
        # Tool mode is Add-only, decided by WHERE the dialog was opened from
        # (Tools page active → topbar button says "Add Tool" → as_tool=True).
        # Location-based classification replaced the "Add as Tool" checkbox:
        # no state to gate, nothing to mis-tick. Edit never uses this — it
        # preserves the entry's stored is_tool. Tools are Proton-only, so
        # tool mode locks the runner (pills hidden, cur forced to proton).
        self._as_tool = bool(as_tool) and not game
        # Single noun for every user-facing string in this dialog — covers
        # Add-flow tool mode AND editing an existing tool. Wording sweep:
        # tools kept reading "game" in titles, placeholders, prompts.
        self._entity = "tool" if (self._as_tool or bool(self.game.get("is_tool"))) else "game"
        # What the user reads for that entity — "game", or UTIL_NOUN for tools.
        self._noun = _util if self._entity == "tool" else "game"
        if self._as_tool:
            self.setWindowTitle(f"Add {UTIL_NOUN}")
        elif not game:
            self.setWindowTitle("Add Game")
        else:
            self.setWindowTitle(f"Edit {UTIL_NOUN}" if self._entity == "tool" else "Edit Game")
        self.setMinimumWidth(620 + self._SHADOW * 2)
        self.setMaximumWidth(620 + self._SHADOW * 2)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._pending_cover_path = ""
        self._tmp_prefix_path: "Path | None" = None   # prefix created before game is saved
        self._browse_exe_stash: str = ""   # exe path stashed when switching to Install mode
        self._run_in_prefix_worker = None   # set while an installer/exe is running in the prefix
        self._runner_btns = []
        self._dw = None
        # Tracks whether gog_combo.currentIndexChanged is wired to _on_gog_game_picked.
        # PyQt6's connect() does NOT raise on a duplicate, so we can't rely on
        # try/except to stay single-connected — we track state explicitly instead.
        self._gog_picked_connected = False
        # The last name NAGO itself filled in. A Browse/scan may replace the
        # name only while it's empty or still this value — never one you typed.
        self._name_auto = ""
        self._build()
        # Initial evaluation — Edit opens with fields already populated, so the
        # pill must reflect a converted entry without waiting for an edit.
        self._refresh_nwjs_pill()
        self._cap_size_to_screen()
        self._centered_once = False


    def _cap_size_to_screen(self):
        """Set a maximum height that fits within the screen's available area."""
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 24
        max_h = max(self.minimumHeight() or 200, avail.height() - margin * 2)
        self.setMaximumHeight(max_h)
        # Width is fixed at 620 — no max_w override needed

    def _target_screen(self):
        screen = None
        if self.parent() is not None and self.parent().window() is not None:
            screen = self.parent().window().screen()
        if screen is None:
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        return screen

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            self._cap_size_to_screen()

    def _lock_height(self):
        # One height for every entry kind (Add included): the sections take
        # turns in the one pane, so the tallest section decides — not the
        # runner. 784 fit every section until Display gained its rows: with
        # the OptiScaler name warning (two lines) and the "Game supports" scan
        # line both showing, it needed a scrollbar. +36 = room for each of
        # those two lines to wrap one 18 px line further than measured.
        # The Display tab's worst case (two-line warning + rt-upscaler open)
        # needs 437 px of pane since the Off|NAGO|Proton selector: 840 gives
        # 444. 820 looked like it fit by the content's minimumSizeHint (423),
        # which leaves out word-wrapped lines; the scrollbar still showed.
        # cases_opti_source checks the scrollbar itself at both scales.
        # The Overlay switch on the Frame limiter caption line made that row
        # 17 px taller: 850 is the measured minimum now, 856 keeps the same
        # few pixels of slack 840 had.
        # NAGO ships its own font
        # (Inter), so the measurement holds on every system. A fixed number
        # on purpose — the dialog must not resize itself.
        EDIT_H = 856
        h = EDIT_H

        # setFixedHeight pins min == max, which silently overrides
        # _cap_size_to_screen's setMaximumHeight. Clamp against the screen here
        # so a tall dialog can never push the Save/Cancel footer off a short
        # display: content squashing is recoverable, an unreachable footer is
        # not. Margin matches _cap_size_to_screen (24 * 2).
        screen = self._target_screen()
        if screen is not None:
            _avail_h = screen.availableGeometry().height() - 48
            if _avail_h > 400:
                h = min(h, _avail_h)

        self.setFixedHeight(h)

    def _build(self):
        # Outer transparent layout — QDialog itself is transparent so rounded corners work
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        # Banner flush with the dialog edge; each layout insets its own body
        # and the footer.
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ── Parking holder ────────────────────────────────────────────────
        # Widgets move directly into their Add or Edit layout. Unused controls stay
        # here: a hidden parent, so their values still save and a show() from
        # a type-change handler can't turn them into stray top-level windows.
        self._park = QWidget(root)
        self._park.hide()

        # Default to Proton for the Add flow; keep the stored value when editing
        cur = self.game.get("game_type") or ("proton" if not self.game else "native")
        if self._as_tool:
            cur = "proton"  # tools are Proton-only; runner pills hidden below

        self._build_runner_header(cur)

        # ── Type combo — the entry kind; never shown ───────────────────────
        # The save path and every type-change handler read it. Edit fixes it
        # at open; in Add the runner pills and Import sources set it.
        self.type_combo = NAGOComboBox()
        self.type_combo.setObjectName("dlgCombo")
        for label, value in [("Native", "native"), ("Proton", "proton"),
                              ("GOG", "gog"), ("Steam", "steam")]:
            self.type_combo.addItem(label, userData=value)
        idx_for_type = {"native": 0, "proton": 1, "gog": 2, "steam": 3}.get(cur, 0)
        self.type_combo.setCurrentIndex(idx_for_type)
        self.type_combo.setVisible(False)  # state only — never shown
        self.type_combo.setParent(self._park)

        if self.game:
            self._build_edit_sources(cur)
        else:
            self._build_add_sources(cur)
        self._load_source(cur)
        self._build_prefix_tools()
        self._build_display_controls()
        if self.game.get("id"):
            self._build_backup_card()
        if cur == "steam":
            self._build_steam_controls()
        build_launch_fields(self)
        self._build_compatibility_controls()
        self._build_optiscaler_controls()
        self._build_upscale_controls()
        self._connect_wine_controls()

        # Banner + nav + pane. Built before the forced _on_type_change below so
        # its visibility pass sees the widgets in their final home.
        if self.game:
            self._build_edit_v2(layout, cur)
        else:
            self._build_add_v2(layout, cur)

        # Connect after the selected layout and its controls exist.
        # Then fire once to set the correct initial state.
        self.type_combo.currentIndexChanged.connect(self._on_type_change)
        self._on_type_change(idx_for_type)

        self._build_footer(layout)

    def _build_footer(self, layout):
        # ── Footer: Cancel / Save Game ─────────────────────────────────────
        footer_row = QHBoxLayout()
        # "Added on" label — Edit Game only, left-aligned, muted
        if self.game and self.game.get("added_at"):
            try:
                _added_dt = datetime.datetime.fromisoformat(self.game["added_at"])
                _added_str = _added_dt.strftime("%d %b %Y")
            except Exception:
                _added_str = self.game["added_at"]
            _added_lbl = QLabel(f"Added  {_added_str}")
            _added_lbl.setObjectName("fieldHint")
            footer_row.addWidget(_added_lbl)
        footer_row.addStretch()
        cancel_btn = QPushButton("  Cancel")
        cancel_btn.setIcon(ph_icon("x", 22))
        cancel_btn.setObjectName("secondary")
        cancel_btn.clicked.connect(self.reject)
        footer_row.addWidget(cancel_btn)
        # Button matches the dialog mode (same condition as the window title):
        # adding a new game vs saving changes to an existing one. "Save Game"
        # read like a savegame file — actively confusing in a launcher that
        # also manages ludusavi save backups.
        if self.game:
            save_btn = QPushButton("  Save Changes")
            save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        else:
            save_btn = QPushButton(f"  Add {UTIL_NOUN}" if self._as_tool else "  Add Game")
            save_btn.setIcon(ph_icon("plus", 22, "#ffffff"))
        save_btn.setObjectName("primary")
        save_btn.setMinimumWidth(140)  # was fixed — "Save Changes" needs room to grow
        save_btn.clicked.connect(self._save)
        footer_row.addWidget(save_btn)
        layout.addLayout(footer_row)
        footer_row.setContentsMargins(20, 0, 20, 24)
        # The root layout runs at spacing 0 (banner flush with the body), and
        # a child layout with no spacing of its own inherits that — which
        # glued Cancel to Save. Pin the gap explicitly.
        footer_row.setSpacing(14)

    def _game_running_here(self) -> bool:
        gid = self.game.get("id")
        parent = self.parentWidget()
        if gid is None or parent is None:
            return False
        # Edit is parented to the page stack. An entry can also move between
        # Library and Tools while its original controller still owns the session.
        window = parent.window()
        for name in ("library_page", "tools_page"):
            page = getattr(window, name, None)
            if page is not None and page.lifecycle.busy(gid):
                return True
        return False

    def _on_type_change(self, idx):
        kind = self.type_combo.itemData(idx)
        is_proton = (kind == "proton")
        is_steam  = (kind == "steam")
        is_gog    = (kind == "gog")
        is_manual = kind in ("native", "proton")  # types with a manual exe path

        getattr(self, "_sync_wine_toggle_state", lambda: None)()
        # Clear any stale store hint from a previous browse — switching runner
        # means whatever was detected is no longer relevant.
        self._set_store_hint("")

        # Switch to the page for this runner type.
        # Add flow runner page: 0=Native  1=Proton  2=Import(Steam/GOG)
        # Edit flow _src_stack: 0=Native/Proton exe  1=Steam  2=GOG
        if not self.game:
            # In Add flow, kind can be "native", "proton", "steam", or "gog".
            # "steam" and "gog" are sub-states of the Import runner — the
            # runner page stays on Import. Only switch it for genuine runner
            # changes (native/proton).
            _r1 = {"native": 0, "proton": 1}
            if kind in _r1:
                self._add_runner_page = _r1[kind]
                if hasattr(self, "_row2_stack"):
                    self._row2_stack.setCurrentIndex(0)
            # "steam"/"gog" from Import sub-picker: row2/_hint already
            # switched by _on_import_source_picked.
            self._sync_exe_browse_btn_state()
        else:
            _page = {"steam": 1, "gog": 2}.get(kind, 0)
            self._src_stack.setCurrentIndex(_page)

        # Mirror selected game title into the name field; respect current GOG mode.
        # In the add flow, clear a stale auto-populated name when switching to a
        # manual type so the field doesn't mislead before the user browses.
        _is_new = not (self.game and self.game.get("id"))
        if is_steam:
            self._on_steam_game_picked(self.steam_combo.currentIndex())
        elif is_gog:
            if getattr(self, "_gog_mode", "import") != "browse":
                self._on_gog_game_picked(self.gog_combo.currentIndex())
        elif is_manual and _is_new:
            # Switching to Proton/Native in add flow — clear auto-populated name
            # only if the exe field is also empty (nothing browsed yet)
            if not self._active_exe_input().text().strip():
                self.name_input.setPlainText("")

        # The Steam generator's resolution fields prefill lazily, and only for
        # a Steam entry (see _st_num in _build_steam_controls).
        if is_steam:
            # Add can switch to Steam after construction. Keep its controls
            # alive across later runner changes so the user's choices survive.
            if not hasattr(self, "_st_output"):
                self._build_steam_controls()
            self._prefill_steam_gs_res()
        self._vn_jp_locale_cb.setEnabled(is_proton or is_gog)
        self._use_wined3d_cb.setEnabled(is_proton or is_gog)
        self._use_wow64_cb.setEnabled(is_proton or is_gog)
        if hasattr(self, "_legacy_dx_cb"):
            self._legacy_dx_cb.setEnabled(is_proton or is_gog)
        self._use_gstreamer_cb.setEnabled(is_proton or is_gog)
        for w in (self.launch_args_input, self.env_vars_input,
                  self.pre_launch_input, self.post_exit_input):
            w.setEnabled(not is_steam)
        if hasattr(self, "_hdr_cb"):
            # Shown for Steam too: NAGO flips the display into HDR via
            # kscreen-doctor regardless of who owns the process.
            self._hdr_cb.setVisible(True)
        if hasattr(self, "_gamescope_cb"):
            # Gamescope wraps the command, which NAGO never gets to do for a
            # steam:// handoff.
            self._gamescope_cb.setVisible(not is_steam)
        # MangoHud + its FPS dropdown are hidden for Steam for the same
        # reason; Steam users get MangoHud from the Launch Options generator.
        # NW.js disables the same pair instead — see _sync_mangohud_state.
        self._sync_mangohud_state(kind)
        # Resize dialog to fit the new layout, then re-center if needed
        self._lock_height()
        QTimer.singleShot(0, self._snap_inside_screen)

    def _snap_inside_screen(self):
        """Nudge the dialog back inside the screen if any edge spilled over."""
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        geo = self.frameGeometry()
        x, y = geo.left(), geo.top()
        # Bottom edge first, then right
        if geo.bottom() > avail.bottom():
            y = max(avail.top(), avail.bottom() - geo.height())
        if geo.right() > avail.right():
            x = max(avail.left(), avail.right() - geo.width())
        if geo.top() < avail.top():
            y = avail.top()
        if geo.left() < avail.left():
            x = avail.left()
        if (x, y) != (geo.left(), geo.top()):
            self.move(x, y)

    def _save(self):
        entry = saving.validate(self)
        if entry is None:
            return
        self.result_data = saving.collect(self, entry)
        if not saving.confirm_prefix(self, entry.exe_value):
            return
        self._v2_commit_banner()
        self._commit_cover()
        self.accept()

    def reject(self):
        """Clean up any pending cover — DB was never touched so nothing to restore.
        If a temporary prefix was created during Add Game, ask the user whether to keep it."""
        # An installer/exe running in the prefix blocks Cancel/Esc outright:
        # closing here would orphan the wine process with no Stop button left
        # anywhere, and the tmp-prefix prompt below could rmtree a prefix the
        # installer is actively writing into. Blocking (vs auto-terminate) is
        # deliberate — terminate_now() is async, and waiting on it inside
        # reject() would need re-entry handling for zero user benefit over
        # one click on the existing Stop button.
        try:
            _installing = (self._run_in_prefix_worker is not None and
                           self._run_in_prefix_worker.isRunning())
        except RuntimeError:
            _installing = False
        if _installing:
            NAGOMessageBox.warning(
                self, "Installer Still Running",
                f"An installer is still running in this {self._noun}'s prefix.\n\n"
                "Stop it first (the Stop button on the exe row), then close "
                "the dialog."
            )
            return
        # Stop any in-flight cover-download worker first so it can't fire into the
        # dialog as it tears down.
        self._teardown_cover_worker()
        self._v2_discard_banner()
        if self._pending_cover_path and self._pending_cover_path != "__cleared__":
            if Path(self._pending_cover_path).exists():
                Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = ""

        # Warn about orphaned tmp prefix
        if self._tmp_prefix_path and self._tmp_prefix_path.exists():
            box = NAGOMessageBox(
                "question",
                "Wine Prefix Created",
                f"A Wine prefix was created for this {self._noun} but the {self._noun} was not saved:\n\n"
                f"<code>{self._tmp_prefix_path}</code>\n\n"
                f"Delete it now, or keep it to reuse later?",
                parent=self,
                buttons=("Delete", "Keep"),
                default_button="Keep",
            )
            box.exec()
            if box.result_label() == "Delete":
                try:
                    _how = _trash_or_delete_path(self._tmp_prefix_path)
                    _NAGOLog.session(f"[add-game] cancelled Add: temp prefix removed ({_how}): {self._tmp_prefix_path}")
                except Exception as e:
                    _NAGOLog.session(f"[warn] GameDialog.reject: failed to delete tmp prefix {self._tmp_prefix_path}: {e}")
        self._tmp_prefix_path = None

        super().reject()
