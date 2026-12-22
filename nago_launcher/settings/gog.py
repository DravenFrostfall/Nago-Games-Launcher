"""Comet updates, GOG sign-in and clipboard watcher lifecycle."""

from PyQt6.QtCore import QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication, QMessageBox

from ..licenses import ensure_tool_licenses
from ..gog import gog_extract_code, gog_is_logged_in, GOG_LOGIN_URL, gog_logout, GOG_REDIRECT_RE
from ..widgets_base import NAGOMessageBox
from ..tools import (
    _invalidate_comet_version_cache, CometInstallWorker,
    get_comet_version, GOGLoginWorker,
)


class GogTools:
    # ── comet / GOG ───────────────────────────────────────────────────────────
    def _refresh_comet_status(self):
        ver = get_comet_version()
        self._show_tool("comet", ver)
        self._comet_ready = bool(ver)
        self._refresh_gog_login_state()

    def _refresh_gog_login_state(self):
        """Back to the step this sign-in is at, without a message.
        gog_is_logged_in() only checks that a refresh token is on disk — it
        deliberately does not call GOG, so this stays free to run on every
        Settings open."""
        if gog_is_logged_in():
            self._show_gog_step("in")
        else:
            self._show_gog_step("out" if self._comet_ready else "")
        self._gog_note.hide()

    def _show_gog_step(self, step: str):
        """The card is one line, so it shows only what this step needs: "out"
        the sign-in link, "paste" the box for the address, "in" the player
        name and Sign out. Nothing until comet is installed. A leftover
        sign-in still shows "in" then, so it can be removed."""
        self._gog_step = step
        for shown_at, widgets in (
                ("out", (self._gog_login_link,)),
                ("paste", (self._gog_code_input, self._gog_submit_btn)),
                ("in", (self.comet_username_input, self._gog_logout_btn))):
            for w in widgets:
                w.setVisible(step == shown_at)
        self._gog_login_link.setText('<a href="login">Sign in on gog.com</a>')
        self.comet_username_input.setEnabled(self._comet_ready)

    def _gog_status(self, text: str):
        """Progress or an error, in the line under the card."""
        try:
            # One line, whatever the error looks like.
            self._gog_note.setText(" ".join(text.split()))
            self._gog_note.setVisible(bool(text))
        except RuntimeError:
            pass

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
        self._tool_installed("comet")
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
        self._show_gog_step("paste")
        self._gog_status(
            "Copy the full address after signing in. NAGO watches for it for 2 minutes.")
        self._gog_code_input.setFocus()

    def _arm_gog_clipboard(self):
        """Listen for a GOG redirect URL on the clipboard.

        Deliberately narrow: armed only by the sign-in link, disarmed on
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

    def _leave_gog_signin(self):
        """Tools is no longer on screen: stop watching the clipboard, and start
        from the link next time instead of an empty paste box."""
        self._disarm_gog_clipboard()
        if self._gog_step == "paste" and self._gog_submit_btn.isEnabled():
            self._gog_code_input.clear()
            self._refresh_gog_login_state()

    def _on_gog_clip_timeout(self):
        self._disarm_gog_clipboard()
        try:
            if not gog_is_logged_in():
                if self._gog_code_input.text().strip():
                    self._gog_status("Clipboard check ended. Press Sign in to use the pasted URL.")
                else:
                    self._show_gog_step("out")
                    self._gog_status("Clipboard check ended. Use the link to try again.")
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
            self._gog_status("That doesn't look like a GOG redirect URL or code.")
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
            if not self.comet_username_input.text().strip():
                self._gog_status("Signed in. Enter the player name games should show, "
                                 "then Save.")
                self.comet_username_input.setFocus()
        except RuntimeError:
            return

    def _on_gog_login_failed(self, msg: str):
        self._disarm_gog_clipboard()
        try:
            self._gog_code_input.setEnabled(True)
            self._gog_submit_btn.setEnabled(True)
            self._gog_code_input.clear()   # codes are single-use; a retry needs a new one
            self._show_gog_step("out")     # a fresh code starts at the link
            self._gog_status(f"Sign-in failed. {msg} Use the link to try again.")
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
