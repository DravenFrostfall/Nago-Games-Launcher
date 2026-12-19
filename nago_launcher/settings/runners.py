"""Managed umu, Winetricks and Ludusavi status, checks and installation."""

from ..config import load_config
from ..licenses import ensure_tool_licenses
from ..logs import _NAGOLog
from ..widgets_base import NAGOMessageBox
from ..prefix import (
    _invalidate_umu_version_cache, get_umu_version, umu_install_kind,
)
from ..tools import (
    _invalidate_ludusavi_version_cache, _invalidate_winetricks_version_cache,
    get_ludusavi_version, get_winetricks_version, ludusavi_install_kind, LudusaviInstallWorker,
    LudusaviManifestUpdateWorker, UmuInstallWorker,
    UmuVersionSubprocessWorker, winetricks_install_kind,
    WinetricksInstallWorker,
)
from ..backup_engine import manifest_checked_now
from .. import prefix


class RunnerTools:
    def _refresh_umu_status(self):
        kind = umu_install_kind()
        version = get_umu_version()
        self._show_tool("umu", version, bool(kind))
        if kind == "system" and not version:
            self._umu_install_btn.setEnabled(False)
            self._start_version_subprocess_worker()

    def _start_version_subprocess_worker(self):
        """Run umu-run --version in background and update the status label."""
        old = getattr(self, "_umu_ver_worker", None)
        if old is not None and old.isRunning():
            return  # already in flight
        self._umu_ver_worker = UmuVersionSubprocessWorker()
        def _on_ver(ver: str):
            try:
                prefix._umu_version_cache = ver or "installed"
                self._show_tool("umu", prefix._umu_version_cache)
                if self.isVisible() and self._v2_cur == "tools":
                    self._check_tool("umu")
            except RuntimeError:
                pass
        self._umu_ver_worker.got_version.connect(_on_ver)
        self._umu_ver_worker.finished.connect(self._umu_ver_worker.deleteLater)
        self._umu_ver_worker.finished.connect(
            lambda: setattr(self, "_umu_ver_worker", None))
        self._umu_ver_worker.start()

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
        self._tool_installed("umu")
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
        self._show_tool("wt", get_winetricks_version(), bool(winetricks_install_kind()))

    def _install_winetricks(self):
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
        self._tool_installed("wt")
        ensure_tool_licenses()          # its license into licenses/
        _invalidate_winetricks_version_cache()
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()

    def _on_winetricks_install_failed(self, error: str):
        self._refresh_winetricks_status()
        self._wt_install_btn.clearFocus()
        NAGOMessageBox.warning(self, "Install Failed",
                            f"Couldn't download winetricks.\n\n{error}")

    # ── Ludusavi ──────────────────────────────────────────────────────────────
    def _refresh_ludusavi_status(self):
        self._show_tool("lud", get_ludusavi_version(), bool(ludusavi_install_kind()))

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
        self._tool_installed("lud")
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
