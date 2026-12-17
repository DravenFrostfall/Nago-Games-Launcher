"""NW.js runtime selection, OptiScaler and add-on management."""

import os
from pathlib import Path

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QFileDialog

from ..config import browse_dir, get_setting, remember_browse_dir
from ..licenses import ensure_tool_licenses
from ..icons import ph_icon
from ..widgets_base import NAGOMessageBox
from ..optiscaler import (
    get_optiscaler_version, OptiScalerInstallWorker, OptiScalerLatestVersionWorker,
    optiscaler_version_label,
    optiscaler_update_text, get_asi_loader_version, ASILoaderInstallWorker,
    ASILoaderLatestVersionWorker, get_optipatcher_version, OptiPatcherInstallWorker,
    OptiPatcherLatestVersionWorker,
)
from .. import tooltips as tips


class ExtensionTools:
    # Index order of _opti_channel_bar's segments.
    _OPTI_CHANNELS = ("stable", "nightly")

    def _set_opti_channel(self, cfg):
        self._opti_channel_bar.setCurrent(1 if get_setting("optiscaler_channel", cfg) == "nightly" else 0)

    def _opti_channel_value(self) -> str:
        return self._OPTI_CHANNELS[self._opti_channel_bar.current()]

    def _nwjs_path_for_save(self) -> str:
        """Recheck the executable bit in case the runtime has been replaced."""
        _p = self._nwjs_path.strip()
        if _p and not self._nwjs_path_problem(_p):   # never chmod a wrong pick
            self._ensure_nwjs_executable(_p)
        return _p

    @staticmethod
    def _ensure_nwjs_executable(path: str) -> None:
        """chmod +x the NW.js binary if it lacks the bit.

        The tarball from nwjs.io preserves the bit, but it is routinely lost
        via a file manager extract, a copy across filesystems, or a sync tool.
        Doing it here rather than telling the user to run chmod is consistent
        with what already happens anyway: for an NW.js entry exe_path IS this
        binary, and the native launch branch chmods exe_path unconditionally
        before running it. Reporting "not executable" in the hint described a
        state NAGO was about to fix on its own.

        Called on Browse and on settings save — both explicit user acts
        designating this file as an executable. NOT called from the hint
        refresh, which fires on every keystroke: chmod-ing whatever partial
        path happens to match a real file is a silent permission change the
        user never asked for.
        """
        try:
            _p = Path(path)
            if _p.is_file() and not os.access(path, os.X_OK):
                _p.chmod(_p.stat().st_mode | 0o111)
        except Exception:
            pass  # hint will still report the state; launch path retries

    def _browse_nwjs_path(self):
        # Starting folder, most specific first:
        #   1. the folder the field already points at — re-picking should land
        #      among the NW.js files, not somewhere else entirely
        #   2. last_browse_dir — the shared "where you were last browsing" key
        #      the game-exe browse already reads and writes
        #   3. $HOME
        # The chosen folder is written back to last_browse_dir, matching the
        # exe browse. Consequence worth knowing: after picking the runtime, the
        # next Add Game browse opens here too. That is what sharing one key
        # means; a private key would keep the two apart but would also stop
        # this dialog inheriting where you already were.
        _cur = self._nwjs_path.strip()
        start = (str(Path(_cur).parent) if _cur
                 else browse_dir())
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select the NW.js runtime — the file named "nw"', start)
        if path:
            # Not for a file the pill is about to call wrong (nw.exe, a .pak…):
            # picking the wrong file shouldn't change its permissions.
            if not self._nwjs_path_problem(path):
                self._ensure_nwjs_executable(path)
            self._nwjs_path = path
            self._refresh_nwjs_hint()
            remember_browse_dir(self.config, path)

    @staticmethod
    def _nwjs_path_problem(path: str) -> str:
        """Return a specific complaint about a chosen path, or "" if it looks
        like the NW.js binary.

        The pick is ACCEPTED either way — the pill just turns red. Rejecting a
        file the user explicitly chose would be worse than naming the problem,
        because this is a heuristic: a renamed or repackaged binary is still
        valid and only the user can know that.

        nw.exe is called out by name because it is the likely mistake — the
        nwjs.io downloads page offers Windows and Linux side by side, and the
        Windows archive has the same layout.
        """
        _p = Path(path)
        _n = _p.name.lower()
        if _p.is_dir():
            return "That's a folder — pick the \u201cnw\u201d file inside it"
        if _n.endswith(".exe"):
            return "That's the Windows build — download the Linux one"
        if _p.suffix.lower() in (".pak", ".so", ".dat", ".json", ".dll", ".bin", ".txt"):
            return f"That's a {_p.suffix.lower()} file — pick \u201cnw\u201d instead"
        if _n not in ("nw", "nwjs"):
            return f"Expected a file named \u201cnw\u201d, got \u201c{_p.name}\u201d"
        return ""

    def _refresh_nwjs_hint(self):
        """Update the visible status and path without running the binary."""
        _p = self._nwjs_path.strip()
        self._nw_row.setToolTip(_p or tips.NWJS_PICK)
        _problem = ""
        if not _p:
            _text, _state = "Not set", "pending"
        elif not Path(_p).exists():
            _text, _state = "File not found", "error"
        else:
            _problem = self._nwjs_path_problem(_p)
            _text, _state = ("Wrong file", "error") if _problem else ("Ready", "ok")
        # The pill sits in a one-line Tools row, so it carries a short state;
        # the specific complaint goes to its tooltip.
        self._nwjs_hint.setToolTip(
            _problem or (tips.NWJS_UNSET if not _p else ""))
        self._nwjs_hint.setText(_text)
        self._nwjs_hint.setProperty("pillState", _state)
        # Qt does not restyle on a property change by itself — unpolish/polish
        # is what makes the [pillState="..."] selector re-evaluate.
        self._nwjs_hint.style().unpolish(self._nwjs_hint)
        self._nwjs_hint.style().polish(self._nwjs_hint)

    # ── OptiScaler ────────────────────────────────────────────────────────────
    def _refresh_opti_status(self):
        """Pill + button role from the selected channel's copy. No network
        on open. A download still running keeps its progress on the pill."""
        if getattr(self, "_opti_worker", None) is not None:
            return
        ver = get_optiscaler_version(self._opti_channel_value())
        self._opti_stage = "idle"
        if ver:
            self._set_pill(self._opti_ver_pill, optiscaler_version_label(ver), "ok")
            self._set_opti_btn_role("check")
        else:
            self._set_pill(self._opti_ver_pill, "Not installed", "warn")
            self._set_opti_btn_role("install")

    def _set_opti_btn_role(self, role: str):
        self._opti_btn_role = role
        if role == "check":
            self._opti_install_btn.setIcon(ph_icon("arrows-clockwise", 20))
            self._opti_install_btn.setToolTip(tips.CHECK_UPDATES)
        else:
            self._opti_install_btn.setIcon(ph_icon("upload-simple", 20))
            self._opti_install_btn.setToolTip(
                tips.INSTALL_UPDATE if getattr(self, "_opti_stage", "idle") == "update" else tips.install("OptiScaler"))

    def _on_opti_btn(self):
        if getattr(self, "_opti_btn_role", "install") == "check":
            self._check_opti_latest(get_optiscaler_version(self._opti_channel_value()))
        else:
            self._install_opti()

    def _check_opti_latest(self, version: str):
        old = getattr(self, "_opti_check_worker", None)
        if old is not None:
            try:
                old.got_version.disconnect()
            except Exception:
                pass
        self._opti_install_btn.setEnabled(False)
        self._set_pill(self._opti_ver_pill, "checking…", "pending")
        self._opti_check_current = version
        self._opti_check_channel = self._opti_channel_value()
        self._opti_check_worker = OptiScalerLatestVersionWorker(self._opti_check_channel)
        self._opti_check_worker.got_version.connect(self._on_opti_version_check)
        self._opti_check_worker.finished.connect(self._opti_check_worker.deleteLater)
        _w = self._opti_check_worker
        _w.finished.connect(
            lambda w=_w: self._opti_check_worker is w
            and setattr(self, "_opti_check_worker", None))
        self._opti_check_worker.start()

    def _on_opti_version_check(self, latest: str):
        try:
            current = getattr(self, "_opti_check_current", "")
            self._opti_install_btn.setEnabled(True)
            if getattr(self, "_opti_check_channel", "") != self._opti_channel_value():
                self._refresh_opti_status()     # switched channel meanwhile
                return
            shown = optiscaler_version_label(current)

            def _back():
                try:
                    if getattr(self, "_opti_stage", "idle") == "idle":
                        self._set_pill(self._opti_ver_pill, shown or "…", "ok")
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(self._opti_ver_pill, "Check failed", "error")
                QTimer.singleShot(3000, _back)
                return
            diff = optiscaler_update_text(current, latest)
            if not diff:
                self._set_pill(self._opti_ver_pill, "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                self._opti_stage = "update"
                self._set_pill(self._opti_ver_pill, diff, "warn")
                self._set_opti_btn_role("install")
        except RuntimeError:
            return

    def _opti_fetch_channel_if_missing(self):
        """Saved with a new channel: download it if it isn't here yet. Until
        it is, games keep using the other channel's copy."""
        if (get_optiscaler_version(self._opti_channel_value())
                or getattr(self, "_opti_worker", None) is not None):
            return
        self._install_opti()

    def _install_opti(self):
        self._opti_install_btn.setEnabled(False)
        self._opti_worker = OptiScalerInstallWorker(self._opti_channel_value())
        self._opti_worker.progress.connect(
            lambda t: self._set_pill(self._opti_ver_pill, t, "pending"))
        self._opti_worker.finished_ok.connect(self._on_opti_installed)
        self._opti_worker.failed.connect(self._on_opti_install_failed)
        self._opti_worker.finished.connect(self._opti_worker.deleteLater)
        _w = self._opti_worker
        _w.finished.connect(
            lambda w=_w: self._opti_worker is w
            and setattr(self, "_opti_worker", None))
        self._opti_worker.start()

    def _on_opti_installed(self, tag: str):
        ensure_tool_licenses()          # its license into licenses/
        self._opti_worker = None        # done: the pill shows the result again
        try:
            self._opti_install_btn.setEnabled(True)
            self._refresh_opti_status()
        except RuntimeError:
            return

    def _on_opti_install_failed(self, msg: str):
        self._opti_worker = None
        try:
            self._opti_install_btn.setEnabled(True)
            self._set_pill(self._opti_ver_pill, "Failed", "error")
            NAGOMessageBox.warning(self, "OptiScaler Install Failed", msg)
        except RuntimeError:
            return

    # ── OptiPatcher and Ultimate ASI Loader ───────────────────────────────────
    # Two small add-ons from their own GitHub projects, each with its own row:
    # same pill + Check/Install button, same flow, so one set of handlers.
    def _xt(self, kind: str) -> dict:
        if kind == "asi":
            return {"pill": self._asi_ver_pill, "btn": self._asi_install_btn,
                    "ver": get_asi_loader_version, "inst": ASILoaderInstallWorker,
                    "latest": ASILoaderLatestVersionWorker, "name": "Ultimate ASI Loader"}
        return {"pill": self._patcher_ver_pill, "btn": self._patcher_install_btn,
                "ver": get_optipatcher_version, "inst": OptiPatcherInstallWorker,
                "latest": OptiPatcherLatestVersionWorker, "name": "OptiPatcher"}

    def _xt_refresh(self, kind: str):
        x = self._xt(kind)
        ver = x["ver"]()
        setattr(self, f"_{kind}_stage", "idle")
        if ver:
            self._set_pill(x["pill"], ver[:10], "ok")
            x["pill"].setToolTip(tips.build(ver))
            self._xt_role(kind, "check")
        else:
            self._set_pill(x["pill"], "Not installed", "warn")
            x["pill"].setToolTip("")
            self._xt_role(kind, "install")

    def _xt_role(self, kind: str, role: str):
        x = self._xt(kind)
        setattr(self, f"_{kind}_btn_role", role)
        if role == "check":
            x["btn"].setIcon(ph_icon("arrows-clockwise", 20))
            x["btn"].setToolTip(tips.CHECK_UPDATES)
        else:
            x["btn"].setIcon(ph_icon("upload-simple", 20))
            x["btn"].setToolTip(
                tips.INSTALL_UPDATE if getattr(self, f"_{kind}_stage", "idle") == "update"
                else tips.install(x["name"]))

    def _xt_btn(self, kind: str):
        x = self._xt(kind)
        x["btn"].setEnabled(False)
        if getattr(self, f"_{kind}_btn_role", "install") == "check":
            self._set_pill(x["pill"], "checking…", "pending")
            w = x["latest"]()
            w.got_version.connect(lambda v, k=kind: self._xt_checked(k, v))
        else:
            w = x["inst"]()
            w.progress.connect(lambda t, p=x["pill"]: self._set_pill(p, t, "pending"))
            w.finished_ok.connect(lambda _v, k=kind: self._xt_installed(k))
            w.failed.connect(lambda m, k=kind: self._xt_failed(k, m))
        attr = f"_{kind}_worker"
        w.finished.connect(w.deleteLater)
        w.finished.connect(lambda w=w, a=attr: getattr(self, a, None) is w
                           and setattr(self, a, None))
        setattr(self, attr, w)
        w.start()

    def _xt_checked(self, kind: str, latest: str):
        try:
            x = self._xt(kind)
            x["btn"].setEnabled(True)
            current = x["ver"]()

            def _back():
                try:
                    if getattr(self, f"_{kind}_stage", "idle") == "idle":
                        self._xt_refresh(kind)
                except RuntimeError:
                    pass
            if not latest:
                self._set_pill(x["pill"], "Check failed", "error")
                QTimer.singleShot(3000, _back)
            elif latest == current:
                self._set_pill(x["pill"], "Up to date", "ok")
                QTimer.singleShot(3000, _back)
            else:
                setattr(self, f"_{kind}_stage", "update")
                self._set_pill(x["pill"], f"→ {latest[:10]}", "warn")
                self._xt_role(kind, "install")
        except RuntimeError:
            return

    def _xt_installed(self, kind: str):
        ensure_tool_licenses()          # its license into licenses/
        try:
            self._xt(kind)["btn"].setEnabled(True)
            self._xt_refresh(kind)
        except RuntimeError:
            return

    def _xt_failed(self, kind: str, msg: str):
        try:
            x = self._xt(kind)
            x["btn"].setEnabled(True)
            self._set_pill(x["pill"], "Failed", "error")
            NAGOMessageBox.warning(self, f"{x['name']} Install Failed", msg)
        except RuntimeError:
            return
