"""Release checks are scheduled only by a visible Settings → Tools tab."""

import json
import re
import time

from PyQt6 import sip
from PyQt6.QtCore import QIODevice, QSaveFile, QTimer, QUrl, Qt
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QMenu

from .. import config, optiscaler, reshade, tools, tooltips as tips
from ..logs import _NAGOLog

INTERVAL = 30 * 86400
NAMES = {"umu": "umu-launcher", "wt": "Winetricks", "lud": "Ludusavi",
         "comet": "comet", "opti": "OptiScaler", "patcher": "OptiPatcher",
         "asi": "Ultimate ASI Loader", "reshade": "ReShade"}


def _read_checks():
    try:
        data = json.loads(config.CFG_PATH.with_name("tool-updates.json").read_text())
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _write_checks(data):
    path = config.CFG_PATH.with_name("tool-updates.json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        out = QSaveFile(str(path))
        raw = json.dumps(data).encode()
        if (not out.open(QIODevice.OpenModeFlag.WriteOnly)
                or out.write(raw) != len(raw) or not out.commit()):
            raise OSError(out.errorString())
    except OSError as exc:
        _NAGOLog.session(f"[warn] Could not save tool check results: {exc}")


def _worker(key):
    if key.startswith("opti:"):
        return optiscaler.OptiScalerLatestVersionWorker(key.split(":")[1])
    return {"umu": tools.UmuLatestVersionWorker, "wt": tools.WinetricksLatestVersionWorker,
            "lud": tools.LudusaviLatestVersionWorker, "comet": tools.CometLatestVersionWorker,
            "asi": optiscaler.ASILoaderLatestVersionWorker,
            "reshade": reshade.ReShadeLatestVersionWorker,
            "patcher": optiscaler.OptiPatcherLatestVersionWorker}[key]()


def _difference(name, current, latest):
    """None means we can't confirm a result. Empty text means current."""
    if not latest or not current or current == "installed" or max(len(current), len(latest)) > 256:
        return None
    if name == "wt":
        # Upstream revises the script without changing its -next version.
        if latest == "unchanged":
            return ""
        if latest.startswith("changed:"):
            version = latest.removeprefix("changed:")
            if current.removesuffix("-next") == version.removesuffix("-next"):
                return "New revision"
            latest = version
    if name == "opti" and "_" in current:
        dates = [re.search(r"_(\d{8})(?:_|$)", tag) for tag in (current, latest)]
        if not all(dates):
            return None
        if dates[1][1] < dates[0][1]:
            return ""
        return optiscaler.optiscaler_update_text(current, latest)
    if name == "patcher":
        # Rolling builds can change checksum twice on the same day.
        if not all(re.match(r"^\d{4}-\d{2}-\d{2}", v) for v in (current, latest)):
            return None
        if latest == current or latest[:10] < current[:10]:
            return ""
        return "New revision" if latest[:10] == current[:10] else f"→ {latest[:10]}"

    # System binaries sometimes include the program name before the tag.
    pattern = r"\d{8}" if name == "wt" else r"\d+(?:\.\d+)+"
    old = re.search(pattern, current)
    new = re.fullmatch(pattern + (r"(?:-next)?" if name == "wt" else ""), latest.lstrip("v"))
    if not old or not new:
        return None
    installed = tuple(map(int, old[0].split(".")))
    available = tuple(map(int, new[0].removesuffix("-next").split(".")))
    if available <= installed:
        return ""
    return f"→ {latest}" if name in ("asi", "wt") else f"{current} → {latest}"


class ToolUpdates:
    def _tool_key(self, name):
        return f"opti:{self._opti_channel_value()}" if name == "opti" else name

    def _bind_tool(self, name, button, install):
        def activate():
            if self._tool_actions[name] == "check":
                self._check_tool(name, manual=True)
            else:
                install()

        def menu_at(pos):
            menu = QMenu(button)
            if self._tool_actions[name] == "update":
                menu.addAction("Check again", lambda: self._check_tool(name, manual=True))
            if name == "wt" and tools.winetricks_install_kind() == "system":
                menu.addAction(tips.WT_FETCH, install)
            if name == "reshade" and reshade.EFFECTS_DIR.is_dir():
                menu.addAction("Open effects folder", lambda: QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(reshade.EFFECTS_DIR))))
            if not menu.isEmpty():
                menu.exec(button.mapToGlobal(pos))
            menu.deleteLater()

        button.clicked.connect(activate)
        button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        button.customContextMenuRequested.connect(menu_at)

    def _show_tool(self, name, version, installed=None):
        """Keep the install target, label and button in sync, even on channel changes."""
        key = self._tool_key(name)
        installed = bool(version) if installed is None else installed
        self._tool_versions[name] = version
        btn = getattr(self, f"_{name}_install_btn")
        pill = getattr(self, f"_{name}_ver_pill")
        entry = (self._checks or {}).get(key, {})
        latest = entry.get("latest")
        diff = None
        if entry.get("current") == version and isinstance(latest, str):
            diff = _difference(name, version, latest)
        text = version or "…"
        if name == "opti":
            text = optiscaler.optiscaler_version_label(version)
        elif name in ("asi", "patcher"):
            text = version[:10]
        now_label = text
        if not installed:
            action, tip, text, state = "install", tips.install(NAMES[name]), "Not installed", "warn"
        elif diff:
            action, tip, text, state = "update", tips.INSTALL_UPDATE, diff, "warn"
        else:
            action, tip, state = "check", tips.CHECK_UPDATES, "ok"
        self._tool_actions[name] = action
        btn.setToolTip(tip)
        btn.setEnabled(key not in self._tool_checks)
        if key in self._tool_checks and action != "update":
            text, state = "Checking…", "pending"
        self._set_pill(pill, text, state)
        if action == "update" and diff.startswith("→"):
            pill.setToolTip(f"Installed: {now_label}\nAvailable: {diff[2:]}")
        if name in ("asi", "patcher") and version and state == "ok":
            pill.setToolTip(tips.build(version))

    def _tools_opened(self):
        if self._v2_cur != "tools" or not self.isVisible():
            return
        for name in NAMES:
            self._check_tool(name)

    def _check_tool(self, name, manual=False):
        key = self._tool_key(name)
        btn = getattr(self, f"_{name}_install_btn")
        if not btn.isEnabled() or key in self._tool_checks or self._tool_actions[name] == "install":
            return
        if self._checks is None:
            self._checks = _read_checks()
        current = self._tool_versions[name]
        entry = self._checks.setdefault(key, {})
        now = int(time.time())
        last = entry.get("attempt")
        if not manual and isinstance(last, int) and 0 <= now - last < INTERVAL:
            self._show_tool(name, current, True)
            return
        if manual and name == "lud":
            self._refresh_ludusavi_db_quietly()
        # Even a failed or interrupted request should not poll on every visit.
        entry["attempt"] = now
        _write_checks(self._checks)
        worker = _worker(key)
        self._tool_checks[key] = worker
        self._show_tool(name, current, True)
        worker.got_version.connect(lambda latest: self._checked(name, key, current, latest, manual))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _checked(self, name, key, current, latest, manual):
        self._tool_checks.pop(key, None)
        diff = _difference(name, current, latest)
        if diff is not None:
            self._checks[key].update(current=current, latest=latest)
            _write_checks(self._checks)
        if sip.isdeleted(self) or key != self._tool_key(name):
            return
        self._show_tool(name, self._tool_versions[name], True)
        if manual and not diff:
            pill = getattr(self, f"_{name}_ver_pill")
            text = "Check failed" if diff is None else "Up to date"
            self._set_pill(pill, text, "error" if diff is None else "ok")

            def restore():
                if sip.isdeleted(pill) or key != self._tool_key(name):
                    return
                if pill._full == text and getattr(self, f"_{name}_install_btn").isEnabled():
                    self._show_tool(name, self._tool_versions[name], True)
            QTimer.singleShot(3000, restore)

    def _tool_installed(self, key):
        if self._checks is None:
            self._checks = _read_checks()
        self._checks[key] = {"attempt": int(time.time())}
        _write_checks(self._checks)
