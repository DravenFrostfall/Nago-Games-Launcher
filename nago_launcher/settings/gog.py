"""Comet updates, GOG sign-in and clipboard watcher lifecycle."""

from PyQt6.QtCore import QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication, QMessageBox

from ..licenses import ensure_tool_licenses
from ..gog import gog_extract_code, gog_is_logged_in, GOG_LOGIN_URL, gog_logout, GOG_REDIRECT_RE
from ..icons import ph_icon
from ..widgets_base import NAGOMessageBox
from ..tools import (
    _invalidate_comet_version_cache, CometInstallWorker, CometLatestVersionWorker,
    get_comet_version, GOGLoginWorker,
)
from .. import tooltips as tips


class GogTools:
    # ── comet / GOG ───────────────────────────────────────────────────────────
    def _refresh_comet_status(self):
        """Pill + button role from the installed binary; login row from creds.
        Purely local — no network call on Settings open, same rule as the
        other tool cards."""
        ver = get_comet_version()
        self._comet_stage = "idle"
        if ver:
            self._set_pill(self._comet_ver_pill, ver, "ok")
            self._set_comet_btn_role("check")
        else:
            self._set_pill(self._comet_ver_pill, "Not installed", "warn")
            self._set_comet_btn_role("install")
        self._refresh_gog_login_state()
        self._sync_gog_block(bool(ver))

    def _sync_gog_block(self, installed: bool):
        """The GOG sign-in and player name only matter to comet: greyed out
        until it's installed. Sign out stays usable, so a leftover sign-in can
        always be removed."""
        for w in (self._gog_open_btn, self._gog_code_input, self._gog_submit_btn,
                  self.comet_username_input):
            w.setEnabled(installed)
        self._comet_ready = installed
        self._gog_note.setText(
            "Sign-in applies right away, not on Save" if installed
            else "Install comet to sign in to GOG")

    def _set_comet_btn_role(self, role: str):
        self._comet_btn_role = role
        if role == "check":
            self._comet_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._comet_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._comet_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._comet_install_btn.setToolTip(
                tips.INSTALL_UPDATE if getattr(self, "_comet_stage", "idle") == "update" else tips.install("comet"))

    def _refresh_gog_login_state(self):
        """Show sign-in vs signed-in. gog_is_logged_in() only checks that a
        refresh token is on disk — it deliberately does not call GOG, so this
        stays free to run on every Settings open."""
        logged_in = gog_is_logged_in()
        for w in (self._gog_code_input,
                  self._gog_open_btn, self._gog_submit_btn):
            w.setVisible(not logged_in)
        self._gog_logout_btn.setVisible(logged_in)
        # The whole sign-in row folds away once signed in (not just its
        # buttons), so it leaves no empty gap.
        self._gog_signin_row.setVisible(not logged_in)
        if logged_in:
            name = self.comet_username_input.text().strip()
            self._gog_status(f"Signed in as {name}." if name else "Signed in.")
        else:
            self._gog_status("Not signed in.")

    def _gog_status(self, text: str, full: str = ""):
        """Show transient progress or errors in the visible GOG note."""
        try:
            if text.startswith("Signed in") or text == "Not signed in.":
                self._sync_gog_block(getattr(self, "_comet_ready", True))
            else:
                self._gog_note.setText(full or text)
        except RuntimeError:
            pass

    def _on_comet_btn(self):
        if getattr(self, "_comet_btn_role", "install") == "check":
            self._check_comet_latest(get_comet_version())
        else:
            self._install_comet()

    def _check_comet_latest(self, version: str):
        old = getattr(self, "_comet_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._comet_install_btn.setEnabled(False)
        self._set_pill(self._comet_ver_pill, "checking…", "pending")
        self._comet_check_current = version
        self._comet_check_worker = CometLatestVersionWorker()
        self._comet_check_worker.got_version.connect(self._on_comet_version_check)
        self._comet_check_worker.finished.connect(
            self._comet_check_worker.deleteLater)
        # Identity-guarded clear — mirrors the umu/ludusavi race guard.
        _w = self._comet_check_worker
        _w.finished.connect(
            lambda w=_w: self._comet_check_worker is w
            and setattr(self, "_comet_check_worker", None))
        self._comet_check_worker.start()

    def _on_comet_version_check(self, latest: str):
        # Widget may be gone if the app quit during the blocking GET.
        try:
            current = getattr(self, "_comet_check_current", "")
            self._comet_install_btn.setEnabled(True)
            # Restore the version label after the transient status expires.
            def _back():
                try:
                    if getattr(self, "_comet_stage", "idle") == "idle":
                        self._set_pill(self._comet_ver_pill, current or "…", "ok")
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(self._comet_ver_pill, "Check failed", "error")
                QTimer.singleShot(3000, _back)
                return
            if (current or "").lstrip("v").strip() == latest.lstrip("v").strip():
                self._set_pill(self._comet_ver_pill, "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                self._comet_stage = "update"
                self._set_pill(
                    self._comet_ver_pill, f"{current} → {latest}", "warn")
                self._set_comet_btn_role("install")
        except RuntimeError:
            return

    def _install_comet(self):
        self._comet_install_btn.setEnabled(False)
        self._comet_worker = CometInstallWorker()
        self._comet_worker.progress.connect(
            lambda t: self._set_pill(self._comet_ver_pill, t, "pending"))
        self._comet_worker.finished_ok.connect(self._on_comet_installed)
        self._comet_worker.failed.connect(self._on_comet_install_failed)
        self._comet_worker.finished.connect(self._comet_worker.deleteLater)
        _w = self._comet_worker
        _w.finished.connect(
            lambda w=_w: self._comet_worker is w
            and setattr(self, "_comet_worker", None))
        self._comet_worker.start()

    def _on_comet_installed(self, tag: str):
        ensure_tool_licenses()          # its license into licenses/
        try:
            self._comet_install_btn.setEnabled(True)
            _invalidate_comet_version_cache()
            self._refresh_comet_status()
        except RuntimeError:
            return

    def _on_comet_install_failed(self, msg: str):
        try:
            self._comet_install_btn.setEnabled(True)
            self._set_pill(self._comet_ver_pill, "Failed", "error")
            NAGOMessageBox.warning(self, "comet Install Failed", msg)
        except RuntimeError:
            return

    def _on_gog_open_login(self):
        """Open GOG's OAuth page in the user's browser, then watch the clipboard.

        A loopback redirect is impossible here — redirect_uri is registered
        against Galaxy's OAuth client and cannot be changed — and NAGO has no
        embedded browser, so the code cannot be captured automatically. Every
        other Linux GOG client (Heroic, Lutris, Minigalaxy) solves this by
        being the browser; NAGO watches the clipboard instead, which removes
        the paste step without taking on a browser engine.
        """
        QDesktopServices.openUrl(QUrl(GOG_LOGIN_URL))
        self._arm_gog_clipboard()
        self._gog_status(
            "Watching clipboard…",
            "Log in, then copy the whole address bar — NAGO picks it up "
            "automatically. Already signed in? The page may flash past; copy "
            "it anyway. Watching the clipboard for 2 minutes."
        )
        self._gog_code_input.setFocus()

    def _arm_gog_clipboard(self):
        """Listen for a GOG redirect URL on the clipboard.

        Deliberately narrow: armed only by the Get code button, disarmed on
        success, on failure, on leaving the tab, and after two minutes (roughly
        an authorization code's own lifetime). Only GOG_REDIRECT_RE matches are
        acted on; anything else is discarded without being stored or logged.
        """
        self._disarm_gog_clipboard()
        cb = QApplication.clipboard()
        if cb is None:
            return
        cb.dataChanged.connect(self._on_gog_clipboard_changed)
        self._gog_clip_armed = True
        self._gog_clip_timer = QTimer(self)
        self._gog_clip_timer.setSingleShot(True)
        self._gog_clip_timer.timeout.connect(self._on_gog_clip_timeout)
        self._gog_clip_timer.start(120_000)

    def _disarm_gog_clipboard(self):
        if getattr(self, "_gog_clip_armed", False):
            cb = QApplication.clipboard()
            if cb is not None:
                try:
                    cb.dataChanged.disconnect(self._on_gog_clipboard_changed)
                except (TypeError, RuntimeError):
                    pass
        self._gog_clip_armed = False
        t = getattr(self, "_gog_clip_timer", None)
        if t is not None:
            t.stop()

    def _on_gog_clip_timeout(self):
        self._disarm_gog_clipboard()
        try:
            if not gog_is_logged_in():
                self._gog_status(
                    "Stopped watching.",
                    "Stopped watching the clipboard. Paste the URL in the "
                    "field, or press the globe button again to reopen the "
                    "login page and restart the 2-minute watch.")
        except RuntimeError:
            pass

    def _on_gog_clipboard_changed(self):
        try:
            cb = QApplication.clipboard()
            text = cb.text() if cb is not None else ""
        except RuntimeError:
            return
        m = GOG_REDIRECT_RE.search(text or "")
        if not m:
            return   # not a GOG redirect — ignored, not retained
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setText(m.group(1))
            self._on_gog_submit_code()
        except RuntimeError:
            return

    def _on_gog_submit_code(self):
        code = gog_extract_code(self._gog_code_input.text())
        if not code:
            self._gog_status(
                "Not a GOG code.",
                "That doesn't look like a GOG redirect URL or code.")
            return
        self._gog_code_input.setEnabled(False)
        self._gog_submit_btn.setEnabled(False)
        self._gog_status("Exchanging code with GOG…")
        self._gog_worker = GOGLoginWorker(code)
        self._gog_worker.finished_ok.connect(self._on_gog_login_ok)
        self._gog_worker.failed.connect(self._on_gog_login_failed)
        self._gog_worker.finished.connect(self._gog_worker.deleteLater)
        _w = self._gog_worker
        _w.finished.connect(
            lambda w=_w: self._gog_worker is w
            and setattr(self, "_gog_worker", None))
        self._gog_worker.start()

    def _on_gog_login_ok(self):
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setEnabled(True)
            self._gog_submit_btn.setEnabled(True)
            self._gog_code_input.clear()   # code is spent; never keep it around
            self._refresh_gog_login_state()
        except RuntimeError:
            return

    def _on_gog_login_failed(self, msg: str):
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setEnabled(True)
            self._gog_submit_btn.setEnabled(True)
            self._gog_code_input.clear()   # codes are single-use; a retry needs a new one
            self._gog_status("Sign-in failed.",
                             msg + " Get a fresh code and try again.")
        except RuntimeError:
            return

    def _on_gog_logout(self):
        if NAGOMessageBox.question(
            self, "Sign Out of GOG",
            "Remove NAGO's stored GOG credentials?\n\n"
            "This does not revoke access on GOG's side — do that from your "
            "GOG account page if you need to."
        ) != QMessageBox.StandardButton.Yes:
            return
        gog_logout()
        self._refresh_gog_login_state()
