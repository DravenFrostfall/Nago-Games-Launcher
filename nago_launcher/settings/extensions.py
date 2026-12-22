"""NW.js runtime selection, OptiScaler and add-on management."""

import os
from pathlib import Path

from PyQt6.QtWidgets import QFileDialog

from ..config import browse_dir, get_setting, remember_browse_dir
from ..licenses import ensure_tool_licenses
from ..widgets_base import NAGOMessageBox
from ..optiscaler import (
    get_optiscaler_version, OptiScalerInstallWorker, get_asi_loader_version,
    ASILoaderInstallWorker, get_optipatcher_version, OptiPatcherInstallWorker,
)
from ..reshade import get_reshade_version, ReShadeInstallWorker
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
        if getattr(self, "_opti_worker", None) is None:
            self._show_tool("opti", get_optiscaler_version(self._opti_channel_value()))

    def _opti_changed(self):
        self._refresh_opti_status()
        if self.isVisible() and self._v2_cur == "tools":
            self._check_tool("opti")

    def _install_opti(self):
        self._opti_install_btn.setEnabled(False)
        self._opti_install_key = self._tool_key("opti")
        self._opti_channel_bar.setEnabled(False)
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
        self._tool_installed(self._opti_install_key)
        ensure_tool_licenses()          # its license into licenses/
        self._opti_channel_bar.setEnabled(True)
        self._opti_worker = None        # done: the pill shows the result again
        try:
            self._opti_install_btn.setEnabled(True)
            self._refresh_opti_status()
        except RuntimeError:
            return

    def _on_opti_install_failed(self, msg: str):
        self._opti_channel_bar.setEnabled(True)
        self._opti_worker = None
        try:
            self._opti_install_btn.setEnabled(True)
            self._refresh_opti_status()
            NAGOMessageBox.warning(self, "OptiScaler Install Failed", msg)
        except RuntimeError:
            return

    # ── OptiPatcher, Ultimate ASI Loader and ReShade ──────────────────────────
    # Separate projects, each with its own row:
    # same pill + Check/Install button, same flow, so one set of handlers.
    def _xt(self, kind: str) -> dict:
        if kind == "asi":
            return {"pill": self._asi_ver_pill, "btn": self._asi_install_btn,
                    "ver": get_asi_loader_version, "inst": ASILoaderInstallWorker,
                    "name": "Ultimate ASI Loader"}
        if kind == "reshade":
            return {"pill": self._reshade_ver_pill, "btn": self._reshade_install_btn,
                    "ver": get_reshade_version, "inst": ReShadeInstallWorker,
                    "name": "ReShade"}
        return {"pill": self._patcher_ver_pill, "btn": self._patcher_install_btn,
                "ver": get_optipatcher_version, "inst": OptiPatcherInstallWorker,
                "name": "OptiPatcher"}

    def _xt_refresh(self, kind: str):
        x = self._xt(kind)
        self._show_tool(kind, x["ver"]())

    def _xt_btn(self, kind: str):
        x = self._xt(kind)
        x["btn"].setEnabled(False)
        w = x["inst"]()
        w.progress.connect(lambda t: self._set_pill(x["pill"], t, "pending"))
        w.finished_ok.connect(lambda _v: self._xt_installed(kind))
        w.failed.connect(lambda m: self._xt_failed(kind, m))
        attr = f"_{kind}_worker"
        w.finished.connect(w.deleteLater)
        w.finished.connect(lambda w=w, a=attr: getattr(self, a, None) is w
                           and setattr(self, a, None))
        setattr(self, attr, w)
        w.start()

    def _xt_installed(self, kind: str):
        self._tool_installed(kind)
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
