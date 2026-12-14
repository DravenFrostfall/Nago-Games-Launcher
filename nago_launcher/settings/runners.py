"""Managed umu, Winetricks and Ludusavi status, checks and installation."""

from PyQt6.QtCore import QTimer

from ..config import load_config
from ..licenses import ensure_tool_licenses
from ..logs import _NAGOLog
from ..icons import ph_icon
from ..widgets_base import NAGOMessageBox
from ..prefix import (
    _invalidate_umu_version_cache, find_umu_run, get_umu_version, umu_install_kind,
)
from ..tools import (
    _invalidate_ludusavi_version_cache, _invalidate_winetricks_version_cache,
    get_ludusavi_version, get_winetricks_version, ludusavi_install_kind, LudusaviInstallWorker,
    LudusaviLatestVersionWorker, LudusaviManifestUpdateWorker, UmuInstallWorker,
    UmuLatestVersionWorker, UmuVersionSubprocessWorker, winetricks_install_kind,
    WinetricksInstallWorker,
)
from ..backup_engine import manifest_checked_now
from .. import prefix
from .. import tooltips as tips


class RunnerTools:
    def _refresh_umu_status(self):
        """Repaint the umu row for its install state. Sets the button to its
        IDLE role (check when installed, install when not). Never fires a
        network check — that only happens on a button press."""
        kind = umu_install_kind()
        version = get_umu_version()
        active_path = find_umu_run()
        self._umu_stage = "idle"      # two-stage state: idle | update

        if kind == "system":
            self._set_pill(self._umu_ver_pill, version or "…", "ok")
            self._umu_ver_pill.show()
            if not version:
                self._start_version_subprocess_worker(active_path)
        elif kind == "managed":
            self._set_pill(self._umu_ver_pill, version or "…", "ok")
            self._umu_ver_pill.show()
        else:
            self._set_pill(self._umu_ver_pill, "Not installed", "error")
            self._umu_ver_pill.show()
        # umu_install_kind() returns '' when nothing is installed — this used
        # to compare against "none", so a missing umu showed "Check".
        self._set_umu_btn_role("check" if kind else "install")
        self._umu_install_btn.setEnabled(True)

    def _set_umu_btn_role(self, role: str):
        """Set the umu button's icon + tooltip for its current role.
        role: 'check' (idle, installed), 'install' (not installed OR update
        found — the actual download press)."""
        self._umu_btn_role = role
        if role == "check":
            self._umu_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._umu_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._umu_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._umu_install_btn.setToolTip(
                tips.INSTALL_UPDATE if self._umu_stage == "update" else tips.install("umu-launcher"))

    def _on_umu_btn(self):
        """Button dispatcher: check when idle, install when an update is staged
        (or when nothing is installed yet)."""
        role = getattr(self, "_umu_btn_role", "install")
        if role == "check":
            self._check_umu_latest(get_umu_version())
        else:
            self._install_umu()

    def _check_umu_latest(self, version: str):
        """Start the background GitHub latest-release check for umu.
        Fired only by the check button (never on Settings open)."""
        # Cancel any pending 'up to date'/'failed' revert so it can't clobber
        # this fresh check's pill/state mid-flight.
        if hasattr(self, "_umu_revert_timer"):
            self._umu_revert_timer.stop()
        # Cancel any in-flight previous check. DON'T wait() — the worker's
        # run() is a blocking HTTP GET with no event loop, so wait() would
        # freeze the GUI thread. Disconnect + orphan; finished→deleteLater
        # owns its lifetime.
        old = getattr(self, "_umu_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._umu_install_btn.setEnabled(False)
        self._set_pill(self._umu_ver_pill, "checking…", "pending")
        self._umu_check_current = version
        self._umu_check_worker = UmuLatestVersionWorker()
        self._umu_check_worker.got_version.connect(self._on_umu_version_check)
        self._umu_check_worker.finished.connect(self._umu_check_worker.deleteLater)
        # Identity-guarded clear: an ORPHANED previous check finishing after
        # this one started must not null the slot holding the NEW worker —
        # that un-tracks the live check, so the next press can't cancel it
        # and two checks race the pill (stale "Up to date" over a staged
        # update). Same clobber family as _upscaler_worker.
        _w = self._umu_check_worker
        _w.finished.connect(
            lambda w=_w: self._umu_check_worker is w
            and setattr(self, "_umu_check_worker", None))
        self._umu_check_worker.start()

    def _start_version_subprocess_worker(self, active_path: str):
        """Run umu-run --version in background and update the status label."""
        old = getattr(self, "_umu_ver_worker", None)
        if old is not None and old.isRunning():
            return  # already in flight
        self._umu_ver_worker = UmuVersionSubprocessWorker()
        def _on_ver(ver: str):
            try:
                prefix._umu_version_cache = ver or "installed"
                self._set_pill(self._umu_ver_pill, prefix._umu_version_cache, "ok")
            except RuntimeError:
                pass
        self._umu_ver_worker.got_version.connect(_on_ver)
        self._umu_ver_worker.finished.connect(self._umu_ver_worker.deleteLater)
        self._umu_ver_worker.finished.connect(
            lambda: setattr(self, "_umu_ver_worker", None))
        self._umu_ver_worker.start()

    def _on_umu_version_check(self, latest: str):
        # Bail out gracefully if the widget was destroyed while the worker was running
        try:
            current = getattr(self, "_umu_check_current", "")
            self._on_latest_umu_version(current, latest)
        except RuntimeError:
            # The C++ widget has been deleted — nothing to update
            return

    def _on_latest_umu_version(self, current: str, latest: str):
        self._umu_install_btn.setEnabled(True)
        if not latest:
            # Network/parse failure — brief notice, stay in check role.
            self._set_pill(self._umu_ver_pill, "Check failed", "error")
            self._umu_revert_after(lambda: self._set_pill(
                self._umu_ver_pill, current or "…", "ok"))
            return
        cur_clean = (current or "").lstrip("v").strip()
        lat_clean = latest.lstrip("v").strip()
        try:
            if cur_clean == lat_clean:
                # Up to date — show briefly, then revert pill to the version.
                self._set_pill(self._umu_ver_pill, "Up to date", "ok")
                self._umu_revert_after(lambda: self._set_pill(
                    self._umu_ver_pill, current or "…", "ok"))
            else:
                # Update available — stage the install role.
                self._umu_stage = "update"
                self._set_pill(self._umu_ver_pill, f"{current} → {latest}", "warn")
                self._set_umu_btn_role("install")
        except RuntimeError:
            pass

    def _umu_revert_after(self, fn, ms: int = 3000):
        """Run fn after ms (default 3s), cancelling any previous pending revert.
        Used for the transient 'Up to date' / 'Check failed' pill states so a
        rapid second check press doesn't race the revert."""
        if not hasattr(self, "_umu_revert_timer"):
            self._umu_revert_timer = QTimer(self)
            self._umu_revert_timer.setSingleShot(True)
        try:
            self._umu_revert_timer.timeout.disconnect()
        except Exception:
            pass
        self._umu_revert_timer.timeout.connect(fn)
        self._umu_revert_timer.start(ms)

    def _install_umu(self):
        self._umu_install_btn.setEnabled(False)
        self._set_pill(self._umu_ver_pill, "…", "pending")

        self._umu_worker = UmuInstallWorker()
        self._umu_worker.progress.connect(
            lambda msg: self._umu_ver_pill.setText(msg)
        )
        self._umu_worker.finished_ok.connect(self._on_umu_installed)
        self._umu_worker.failed.connect(self._on_umu_install_failed)
        self._umu_worker.finished.connect(self._umu_worker.deleteLater)
        self._umu_worker.start()

    def _on_umu_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        # The worker wrote umu_version to disk — invalidate the module-level
        # cache so _refresh_umu_status() picks up the freshly installed version.
        _invalidate_umu_version_cache()
        self.config = load_config()
        self._refresh_umu_status()
        self._umu_install_btn.clearFocus()

    def _on_umu_install_failed(self, error: str):
        _invalidate_umu_version_cache()
        self._refresh_umu_status()
        self._umu_install_btn.clearFocus()
        NAGOMessageBox.critical(self, "Install Failed", error)


    # ── Winetricks ────────────────────────────────────────────────────────────

    def _refresh_winetricks_status(self):
        kind    = winetricks_install_kind()
        version = get_winetricks_version()

        if kind == "managed":
            self._set_pill(self._wt_ver_pill, version or "…", "ok")
            self._wt_install_btn.setToolTip(tips.update("Winetricks"))
        elif kind == "system":
            self._set_pill(self._wt_ver_pill, version or "…", "ok")
            self._wt_install_btn.setToolTip(tips.WT_FETCH)
        else:
            self._set_pill(self._wt_ver_pill, "Not installed", "error")
            self._wt_install_btn.setToolTip(tips.install("Winetricks"))
        self._wt_install_btn.setIcon(ph_icon("upload-simple", 20))
        self._wt_install_btn.setEnabled(True)

    def _install_winetricks(self):
        self._wt_before = (winetricks_install_kind(), get_winetricks_version())
        self._wt_install_btn.setEnabled(False)
        self._set_pill(self._wt_ver_pill, "…", "pending")

        self._wt_worker = WinetricksInstallWorker()
        self._wt_worker.progress.connect(
            lambda msg: self._wt_ver_pill.setText(msg)
        )
        self._wt_worker.finished_ok.connect(self._on_winetricks_installed)
        self._wt_worker.failed.connect(self._on_winetricks_install_failed)
        self._wt_worker.finished.connect(self._wt_worker.deleteLater)
        self._wt_worker.start()

    def _on_winetricks_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        _invalidate_winetricks_version_cache()
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()
        # Show the result briefly even if the installed version is current.
        _kind, _ver = getattr(self, "_wt_before", ("", ""))
        if _kind == "managed" and _ver and _ver == get_winetricks_version():
            self._set_pill(self._wt_ver_pill, "Up to date", "ok")

            def _back(v=_ver):
                try:
                    if self._wt_ver_pill.text() == "Up to date":
                        self._set_pill(self._wt_ver_pill, v, "ok")
                except RuntimeError:
                    pass
            QTimer.singleShot(3000, _back)

    def _on_winetricks_install_failed(self, error: str):
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()
        NAGOMessageBox.warning(self, "Install Failed",
                            f"Couldn't download winetricks.\n\n{error}")

    # ── Ludusavi ──────────────────────────────────────────────────────────────
    def _refresh_ludusavi_status(self):
        """Repaint the ludusavi row. Sets the button to its IDLE role (check
        when installed, install when not). Never fires a network check — that
        happens only on a button press, mirroring umu."""
        kind    = ludusavi_install_kind()
        version = get_ludusavi_version()
        self._lud_stage = "idle"      # idle | update

        if kind in ("managed", "system"):
            self._set_pill(self._lud_ver_pill, version or "…", "ok")
        else:
            self._set_pill(self._lud_ver_pill, "Not installed", "error")
        self._set_lud_btn_role("check" if kind else "install")   # '' = not installed
        self._lud_install_btn.setEnabled(True)

    def _set_lud_btn_role(self, role: str):
        self._lud_btn_role = role
        if role == "check":
            self._lud_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._lud_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._lud_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._lud_install_btn.setToolTip(
                tips.INSTALL_UPDATE if self._lud_stage == "update" else tips.install("Ludusavi"))

    def _on_lud_btn(self):
        role = getattr(self, "_lud_btn_role", "install")
        if role == "check":
            self._check_ludusavi_latest(get_ludusavi_version())
        else:
            self._install_ludusavi()

    def _check_ludusavi_latest(self, version: str):
        """Background GitHub latest-release check for ludusavi — button only."""
        if hasattr(self, "_lud_revert_timer"):
            self._lud_revert_timer.stop()
        old = getattr(self, "_lud_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._lud_install_btn.setEnabled(False)
        self._set_pill(self._lud_ver_pill, "checking…", "pending")
        self._lud_check_current = version
        self._refresh_ludusavi_db_quietly()
        self._lud_check_worker = LudusaviLatestVersionWorker()
        self._lud_check_worker.got_version.connect(self._on_ludusavi_version_check)
        self._lud_check_worker.finished.connect(self._lud_check_worker.deleteLater)
        # Identity-guarded clear — see _check_umu_latest for the race.
        _w = self._lud_check_worker
        _w.finished.connect(
            lambda w=_w: self._lud_check_worker is w
            and setattr(self, "_lud_check_worker", None))
        self._lud_check_worker.start()

    def _on_ludusavi_version_check(self, latest: str):
        # Mirrors _on_umu_version_check: bail out gracefully if the widget was
        # destroyed while the worker's blocking HTTP GET was still running
        # (app quit mid-check). The umu path had this guard; this one didn't,
        # so the unguarded setEnabled() below could raise on shutdown.
        try:
            current = getattr(self, "_lud_check_current", "")
            self._on_latest_ludusavi_version(current, latest)
        except RuntimeError:
            return

    def _on_latest_ludusavi_version(self, current: str, latest: str):
        self._lud_install_btn.setEnabled(True)
        if not latest:
            self._set_pill(self._lud_ver_pill, "Check failed", "error")
            self._lud_revert_after(lambda: self._set_pill(
                self._lud_ver_pill, current or "…", "ok"))
            return
        cur_clean = (current or "").lstrip("v").strip()
        lat_clean = latest.lstrip("v").strip()
        try:
            if cur_clean == lat_clean:
                self._set_pill(self._lud_ver_pill, "Up to date", "ok")
                self._lud_revert_after(lambda: self._set_pill(
                    self._lud_ver_pill, current or "…", "ok"))
            else:
                self._lud_stage = "update"
                self._set_pill(self._lud_ver_pill, f"{current} → {latest}", "warn")
                self._set_lud_btn_role("install")
        except RuntimeError:
            pass

    def _lud_revert_after(self, fn, ms: int = 3000):
        if not hasattr(self, "_lud_revert_timer"):
            self._lud_revert_timer = QTimer(self)
            self._lud_revert_timer.setSingleShot(True)
        try:
            self._lud_revert_timer.timeout.disconnect()
        except Exception:
            pass
        self._lud_revert_timer.timeout.connect(fn)
        self._lud_revert_timer.start(ms)

    def _install_ludusavi(self):
        self._lud_install_btn.setEnabled(False)
        self._set_pill(self._lud_ver_pill, "…", "pending")

        self._lud_worker = LudusaviInstallWorker()
        self._lud_worker.progress.connect(
            lambda msg: self._lud_ver_pill.setText(msg)
        )
        self._lud_worker.finished_ok.connect(self._on_ludusavi_installed)
        self._lud_worker.failed.connect(self._on_ludusavi_install_failed)
        self._lud_worker.finished.connect(self._lud_worker.deleteLater)
        self._lud_worker.start()

    def _on_ludusavi_installed(self, version: str):
        ensure_tool_licenses()          # its license into licenses/
        _invalidate_ludusavi_version_cache()
        self.config = load_config()
        self._refresh_ludusavi_status()
        self._lud_install_btn.clearFocus()

    def _on_ludusavi_install_failed(self, error: str):
        _invalidate_ludusavi_version_cache()
        self._refresh_ludusavi_status()
        self._lud_install_btn.clearFocus()
        NAGOMessageBox.warning(self, "Install Failed",
                            f"Couldn't download Ludusavi.\n\n{error}")

    def _refresh_ludusavi_db_quietly(self):
        """Check also refreshes the game-save database (it replaced the
        Update database button). Silent: ludusavi skips the download when
        nothing changed, and a failure only means the current data stays."""
        if getattr(self, "_lud_db_quiet", None) is not None:
            return
        w = LudusaviManifestUpdateWorker()
        self._lud_db_quiet = w

        def _ok(_status):
            manifest_checked_now()

        def _done():
            self._lud_db_quiet = None
        w.finished_ok.connect(_ok)
        w.failed.connect(lambda e: _NAGOLog.session(f"[ludusavi] manifest refresh failed: {e}"))
        w.finished.connect(_done)
        w.finished.connect(w.deleteLater)
        w.start()
