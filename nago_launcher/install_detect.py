"""Working out what an installer installed: exe ranking, uninstall keys, the installed-exe picker."""

import json
import re
from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizeGrip, QVBoxLayout,
)

from .logs import _NAGOLog
from .db import load_config, merge_save_config
from .icons import ph_icon
from .widgets_base import _NAGODialog, LeftDoubleClickList, NAGOCheckBox


_HOURS_AGO_MAX = 6      # "5 hours ago" is the last clock count; then "Today"/"Yesterday"


def _format_last_played(last_played: str, exact: bool = False) -> str:
    """Stored last_played (SQLite datetime('now'), UTC) as readable text.

    Default: relative. Within the last few hours it counts the clock
    ("Just now", "1 minute ago", "45 minutes ago", "3 hours ago"); after
    that "Today", "Yesterday", "3 days ago", "2w ago" …,
    counted in LOCAL calendar days — a session at 23:30 is "Yesterday" the
    next morning. (It used to count 24-hour blocks in UTC, so that session
    stayed "Today" until the next evening.)

    exact=True: the local date and time for the hover tooltip, e.g.
    "Mon 9 Nov 2026, 21:34" — English names, like build_display(). Empty
    string when there's nothing to show."""
    if not last_played:
        return "" if exact else "Never"
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(last_played.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone()
        if exact:
            wd = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[local.weekday()]
            mo = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug",
                  "Sep", "Oct", "Nov", "Dec")[local.month - 1]
            return f"{wd} {local.day} {mo} {local.year}, {local:%H:%M}"
        now = datetime.now().astimezone()
        mins = int((now - local).total_seconds() // 60)
        if mins < 1:
            return "Just now"
        if mins < 60:
            return "1 minute ago" if mins == 1 else f"{mins} minutes ago"
        if mins < _HOURS_AGO_MAX * 60:
            h = mins // 60
            return "1 hour ago" if h == 1 else f"{h} hours ago"
        days = (now.date() - local.date()).days
        if days <= 0:
            return "Today"
        elif days == 1:
            return "Yesterday"
        elif days < 7:
            return f"{days} days ago"
        elif days < 30:
            weeks = days // 7
            return f"{weeks}w ago"
        elif days < 365:
            months = days // 30
            return f"{months}mo ago"
        else:
            years = days // 365
            return f"{years}y ago"
    except Exception:
        return "" if exact else "Unknown"


# ── Add / Edit Game Dialog ─────────────────────────────────────────────────────
# Module-level keepalive for cover-download workers detached from a closing
# GameDialog. A dialog can be dismissed (Cancel or Save) while a cover download
# is still mid-request. SGDBWorker.run() is a blocking network call with no event
# loop, so it can't be interrupted cleanly — quit()/wait() would either no-op or
# freeze the GUI for the request timeout. Instead we disconnect the dialog's slots
# (so nothing fires into the dead dialog) and park the worker here so it isn't
# garbage-collected while its thread is still alive — which would crash on SIP
# cleanup. Each worker self-evicts from the set when it finishes.
_DETACHED_COVER_WORKERS: "set" = set()


# ── Installed-exe detection (Stage 3a) ───────────────────────────────────────
# After a Proton install finishes, diff the prefix's .exe set to find what the
# installer added, so the user doesn't have to hunt through Program Files for
# the launch exe. Deterministic — filesystem only, no registry, no .lnk parsing.

# Path-level: match anywhere in the relative path (directory names). Basename
# alone misses these — e.g. GalaxyUpdater.exe sits under a "redists" DIR, its
# own filename has no "redist" in it.
_INSTALL_JUNK_PATH_TOKENS = (
    "redist", "vcredist", "vc_redist", "dxsetup", "dotnetfx", "dotnet",
    "dxwebsetup", "overlay", "injected",
)
# Name-level: match against the basename only, so a legitimately-named launch
# exe elsewhere in the tree (e.g. some other app's "Service.exe") isn't caught
# by a directory match that doesn't apply to it.
_INSTALL_JUNK_NAME_TOKENS = (
    "unins", "setup", "crashreporter", "crashhandler", "crashpad", "crashsender",
    "helper", "service", "updater", "notification", "renderer", "launcherpatcher",
)


def _is_junk_installed_exe(rel_path: str) -> bool:
    """True for installer/runtime/uninstaller/background-service noise that
    isn't the launch exe. Takes a path RELATIVE TO drive_c (not just the
    basename) — path tokens need directory context to match at all."""
    p = rel_path.lower()
    n = Path(rel_path).name.lower()
    return (any(tok in p for tok in _INSTALL_JUNK_PATH_TOKENS)
            or any(tok in n for tok in _INSTALL_JUNK_NAME_TOKENS))


# Wine/Proton's own binaries that live OUTSIDE drive_c/windows, plus installer
# scratch dirs. These must always be dropped: on a fresh prefix the pre-install
# snapshot is empty (NAGO only mkdirs an empty dir — umu builds the prefix
# during the install run), so Wine's stock Program Files exes would otherwise
# count as "newly installed" and flood the picker.
_WINE_BUILTIN_EXES = frozenset({
    "iexplore.exe", "wmplayer.exe", "msiexec.exe", "winemine.exe", "notepad.exe",
    "wordpad.exe", "explorer.exe", "regedit.exe", "control.exe", "winecfg.exe",
    "wineboot.exe", "services.exe", "rundll32.exe", "winhlp32.exe", "hh.exe",
    "presentationfontcache.exe", "wusa.exe", "conhost.exe", "cmd.exe",
    "winedbg.exe", "oleview.exe", "wineconsole.exe",
})
_WINE_BUILTIN_DIRS = frozenset({
    "internet explorer", "windows media player", "common files", "windows nt",
    "windows photo viewer", "windows sidebar", "uninstall information",
    "windows mail", "windows defender", "microsoft.net", "gecko", "mono",
})


def _is_wine_builtin_exe(path: str, dc) -> bool:
    """True for Wine's stock binaries and installer temp extractions."""
    try:
        rel = Path(path).relative_to(dc)
    except ValueError:
        return False
    if rel.name.lower() in _WINE_BUILTIN_EXES:
        return True
    parts = [p.lower() for p in rel.parts[:-1]]
    if any(p in _WINE_BUILTIN_DIRS for p in parts):
        return True
    if "temp" in parts:          # users/<u>/Temp, AppData/Local/Temp
        return True
    return False


def _scan_prefix_exes(pfx) -> set:
    """All .exe under <prefix>/drive_c EXCEPT the Wine system tree
    (drive_c/windows) — installers never target it, and including it would flood
    a fresh-prefix diff with hundreds of Wine binaries. Absolute path strings."""
    out: set = set()
    try:
        dc = Path(pfx) / "drive_c"
        if not dc.is_dir():
            return out
        for p in dc.rglob("*.[eE][xX][eE]"):
            try:
                rel = p.relative_to(dc)
            except ValueError:
                continue
            if rel.parts and rel.parts[0].lower() == "windows":
                continue
            try:
                if p.is_file():
                    out.add(str(p))
            except OSError:
                pass
    except Exception:
        pass
    return out


# ── Registry-based install detection (Stage 3b) ──────────────────────────────
# The filesystem diff (_scan_prefix_exes) only sees drive_c. An installer that
# targets another Wine drive letter (D:/W:/… mapped via dosdevices to a real
# Linux library) lands OUTSIDE drive_c, so the diff finds nothing. The prefix's
# registry records the install regardless of which drive it landed on: each
# installer writes an Uninstall key with InstallLocation (the folder) and often
# DisplayIcon (the launch exe), as Windows paths we translate back via the
# dosdevices symlinks. Verified against real GOG output: registry flushes to
# system.reg before the install worker returns (proton's wineserver -w), and
# InstallLocation is clean even for W:-drive installs the diff can't reach.

_REG_UNINSTALL_RE = re.compile(r'\\\\Uninstall\\\\(.+)$', re.IGNORECASE)
_REG_VALUE_RE     = re.compile(r'^"([^"]+)"=(?:str\(\d+\):)?"(.*)"$')
_REG_WANTED_VALUES = ("DisplayName", "DisplayIcon", "InstallLocation", "UninstallString")
_REG_ICON_SUFFIX_RE = re.compile(r'^(.*?\.exe)\s*,\s*-?\d+$', re.IGNORECASE)

# Redistributables/runtimes write their own Uninstall keys during a game
# install; filter them out by DisplayName so they never win the diff.
_UNINSTALL_JUNK_NAME_TOKENS = (
    "microsoft visual c++", "visual c++", "directx", "vcredist",
    ".net framework", "wine mono", "wine gecko", "dotnet",
    "redistributable", "runtime", "physx",
)


def _is_junk_uninstall_name(name: str) -> bool:
    n = (name or "").lower()
    return any(tok in n for tok in _UNINSTALL_JUNK_NAME_TOKENS)


def _wine_reg_unescape(s: str) -> str:
    """Collapse Wine's registry escapes in a value string: \\\\ → \\, \\" → ",
    and \\xNNNN (a UTF-16 code unit, used for non-ASCII names like CJK titles)
    → the character. A lone \\x is always an escape here — Wine always doubles a
    literal path backslash to \\\\ — so decoding it can't corrupt a real path."""
    out = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt in ("\\", '"'):
                out.append(nxt)
                i += 2
                continue
            if nxt == "x" and i + 6 <= n:
                hx = s[i + 2:i + 6]
                if len(hx) == 4 and all(ch in "0123456789abcdefABCDEF" for ch in hx):
                    try:
                        out.append(chr(int(hx, 16)))
                        i += 6
                        continue
                    except ValueError:
                        pass
        out.append(c)
        i += 1
    return "".join(out)


def _scan_uninstall_keys(pfx) -> dict:
    """Parse <prefix>/system.reg → {subkey_id: {field: value}} for every entry
    under an ...\\Uninstall\\ path. Captures DisplayName/DisplayIcon/
    InstallLocation/UninstallString, values unescaped. Best-effort, never
    raises — a parse failure just yields {} and the caller falls back to the
    drive_c diff."""
    out: dict = {}
    try:
        reg = Path(pfx) / "system.reg"
        if not reg.is_file():
            return out
        cur_id = None
        cur = None
        with reg.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if line.startswith("["):
                    if cur_id is not None and cur:
                        out[cur_id] = cur
                    cur_id = None
                    cur = None
                    head = line[1:].split("]", 1)[0]
                    m = _REG_UNINSTALL_RE.search(head)
                    if m:
                        cur_id = m.group(1)
                        cur = {}
                    continue
                if cur is None:
                    continue
                mv = _REG_VALUE_RE.match(line)
                if mv and mv.group(1) in _REG_WANTED_VALUES:
                    cur[mv.group(1)] = _wine_reg_unescape(mv.group(2))
        if cur_id is not None and cur:
            out[cur_id] = cur
    except Exception:
        pass
    return out


def _win_path_for_wine(host_path: str) -> str:
    """Convert a host path inside a Wine prefix's drive_c to the Windows-style
    path Wine itself uses — e.g. '.../drive_c/Program Files/App/app.exe' ->
    'C:\\Program Files\\App\\app.exe'. The reverse of _translate_wine_path.

    Returns '' when host_path isn't under any drive_c segment — nothing sane
    to map (a path outside the prefix entirely). Only handles the C: drive;
    NAGO never launches an exe from a mapped secondary drive letter.
    """
    try:
        parts = Path(host_path).resolve().parts
    except Exception:
        return ""
    if "drive_c" not in parts:
        return ""
    idx = parts.index("drive_c")
    rest = parts[idx + 1:]
    if not rest:
        return ""
    return "C:\\" + "\\".join(rest)


def _translate_wine_path(win_path: str, pfx) -> str:
    """Translate a Windows path ('W:\\LinuxGames\\Foo') to its real Linux path
    via the prefix's dosdevices drive symlinks. Returns '' when the input isn't
    a drive-letter path or the drive has no mapping. Path.resolve() collapses
    the doubled separators and the ../drive_c relative link for C:."""
    win_path = (win_path or "").strip().strip('"')
    if len(win_path) < 2 or win_path[1] != ":":
        return ""
    drive = win_path[0].lower()
    rest = win_path[2:].replace("\\", "/").lstrip("/")
    dd = Path(pfx) / "dosdevices" / f"{drive}:"
    if not (dd.is_symlink() or dd.exists()):
        return ""
    try:
        base = str(dd.resolve()).rstrip("/")
    except Exception:
        return ""
    full = base + ("/" + rest if rest else "")
    try:
        return str(Path(full)) or "/"
    except Exception:
        return full.rstrip("/") or "/"


def _resolve_gog_info(install_dir: str):
    """If install_dir holds GOG offline-installer manifests, return
    (exe_abs_or_'', clean_name) for the BASE game. Base = the goggame-*.info
    whose gameId == rootGameId AND which carries a playTasks entry; DLC .info
    files differ on rootGameId and have empty playTasks, so they're skipped
    (verified against a 6-DLC install). exe='' means the manifest resolved a
    launch path that doesn't exist on disk — caller falls back to a scan but
    keeps the name. Returns (None, None) when there's no GOG manifest at all."""
    try:
        d = Path(install_dir)
        if not d.is_dir():
            return (None, None)
        for info in sorted(d.glob("goggame-*.info")):
            try:
                data = json.loads(info.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if str(data.get("gameId")) != str(data.get("rootGameId")):
                continue
            tasks = data.get("playTasks") or []
            if not tasks:
                continue
            prim = None
            for t in tasks:
                if t.get("type") == "FileTask" and t.get("isPrimary"):
                    prim = t
                    break
            if prim is None:
                for t in tasks:
                    if (t.get("type") == "FileTask"
                            and t.get("category") == "game" and t.get("path")):
                        prim = t
                        break
            if prim is None or not prim.get("path"):
                continue
            rel = str(prim["path"]).replace("\\", "/").lstrip("/")
            exe = d / rel
            name = (data.get("name") or "").strip()
            return (str(exe) if exe.is_file() else "", name)
    except Exception:
        pass
    return (None, None)


def _remap_prefix_path(old: str, tmp_pfx: str, real_pfx: str) -> str:
    """Rewrite a path living inside tmp_pfx to the same spot under real_pfx.

    Returns "" when there's nothing to do (empty input, or the path isn't inside
    tmp_pfx). Needed because a Proton install writes the program into the
    prefix's drive_c, so exe_path points inside the temp prefix — and _add_game
    renames that prefix on save. Without this the entry keeps a path that no
    longer exists and can never launch.
    """
    old = (old or "").strip()
    if not old or not tmp_pfx:
        return ""
    t = str(tmp_pfx).rstrip("/")
    if old == t or old.startswith(t + "/"):
        return str(real_pfx) + old[len(t):]
    return ""


def _install_exe_rank(path: str):
    """Sort key for pre-selection: shallower directory first, then shorter
    basename. Cheap proxy for 'the app's own launcher' — installers put the
    real entry point near the install root; helpers/services/updaters tend
    to sit deeper or have longer decorated names (GalaxyClient Helper.exe
    vs GalaxyClient.exe)."""
    p = Path(path)
    return (len(p.parts), len(p.name))


def _rank_exe_candidates(exes, root) -> "tuple[list, list]":
    """(candidates, everything) for the installed-exe picker, both ranked.
    Junk (redists, uninstallers, crash handlers) is dropped from candidates;
    if that empties the list, everything is offered instead."""
    root = Path(root)

    def _rel(p):
        try:
            return str(Path(p).relative_to(root))
        except ValueError:
            return p

    all_sorted = sorted(exes, key=_install_exe_rank)
    cands = sorted((p for p in exes if not _is_junk_installed_exe(_rel(p))),
                   key=_install_exe_rank)
    return (cands or all_sorted), all_sorted


def compute_install_result(pfx, pre_set, pre_uninstall) -> dict:
    """Work out what an installer just installed, WITHOUT touching the UI.
    Runs on the Run-in-Prefix worker thread: it walks the install folder or
    the whole drive_c, which froze the dialog for seconds on big games when
    it ran in the finish handler.

    Same decisions as before, in the same order:
      1. Registry Uninstall key added by this install → its InstallLocation
         (works off-drive): GOG .info exe+name, else a real DisplayIcon exe,
         else a scan of just that folder.
      2. No usable key → drive_c exe diff against the pre-install snapshot.

    Returns one of:
      {"kind": "adopt", "exe", "install_dir", "name"}
      {"kind": "pick",  "cands", "all", "root", "folder_mode", "install_dir", "name"}
      {"kind": "owned"}   folder found but no exe in it — skip the diff
      {"kind": "none"}    nothing to go on
    Never raises."""
    pre_uninstall = set(pre_uninstall or ())
    try:
        keys = _scan_uninstall_keys(pfx)
        new_ids = [k for k in keys if k not in pre_uninstall]
        pool = new_ids if new_ids else (list(keys) if not pre_uninstall else [])
        chosen = None
        for kid in pool:
            fields = keys[kid]
            name = (fields.get("DisplayName") or "").strip()
            if _is_junk_uninstall_name(name):
                continue
            loc = (fields.get("InstallLocation") or "").strip()
            folder = _translate_wine_path(loc, pfx) if loc else ""
            if folder and Path(folder).is_dir():
                chosen = (fields, name, folder)
                break
        if chosen:
            fields, name, folder = chosen
            gog_exe, gog_name = _resolve_gog_info(folder)
            if gog_exe:
                return {"kind": "adopt", "exe": gog_exe, "install_dir": folder,
                        "name": gog_name or name}
            icon = (fields.get("DisplayIcon") or "").strip().strip('"')
            m = _REG_ICON_SUFFIX_RE.match(icon)
            if m:
                icon = m.group(1)
            if icon.lower().endswith(".exe"):
                exe_abs = _translate_wine_path(icon, pfx)
                if exe_abs and Path(exe_abs).is_file():
                    return {"kind": "adopt", "exe": exe_abs, "install_dir": folder,
                            "name": name}
            exes = []
            try:
                for p in Path(folder).rglob("*.[eE][xX][eE]"):
                    try:
                        if p.is_file():
                            exes.append(str(p))
                    except OSError:
                        pass
            except Exception:
                exes = []
            if not exes:
                return {"kind": "owned"}
            cands, all_sorted = _rank_exe_candidates(exes, folder)
            if len(cands) == 1:
                return {"kind": "adopt", "exe": cands[0], "install_dir": folder,
                        "name": name}
            return {"kind": "pick", "cands": cands, "all": all_sorted,
                    "root": str(folder), "folder_mode": True,
                    "install_dir": folder, "name": name}
    except Exception:
        pass
    # Fallback: drive_c diff. Wine's own binaries and installer temp are
    # always dropped (on a fresh prefix they are most of the diff).
    try:
        new = _scan_prefix_exes(pfx) - set(pre_set or ())
    except Exception:
        return {"kind": "none"}
    _dc = Path(pfx) / "drive_c"
    new = {p for p in new if not _is_wine_builtin_exe(p, _dc)}
    if not new:
        return {"kind": "none"}
    cands, all_sorted = _rank_exe_candidates(new, _dc)
    if len(cands) == 1:
        return {"kind": "adopt", "exe": cands[0], "install_dir": "", "name": ""}
    return {"kind": "pick", "cands": cands, "all": all_sorted, "root": str(pfx),
            "folder_mode": False, "install_dir": "", "name": ""}


class _InstalledExePicker(_NAGODialog):
    """Pick the launch exe from the set an installer just added to the prefix."""

    def __init__(self, candidates: list, all_candidates: list, prefix: str,
                 parent=None, folder_mode: bool = False):
        super().__init__(parent)
        self.selected: str = ""
        self._cands = list(candidates)
        self._all_cands = list(all_candidates)
        # folder_mode: `prefix` is an install folder (registry InstallLocation
        # scan), so display paths relative to it directly. Default: `prefix` is
        # a Wine prefix and candidates live under its drive_c.
        self._prefix_dc = str(Path(prefix)) if folder_mode else str(Path(prefix) / "drive_c")
        self.setWindowTitle("Pick the launch executable")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._min_w = 560 + self._SHADOW * 2
        self._min_h = 320 + self._SHADOW * 2
        self.setMinimumSize(self._min_w, self._min_h)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        layout = QVBoxLayout(root)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 18, 20, 16)

        title = QLabel("Pick the launch executable")
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        lbl = QLabel("The installer added these programs. Choose the one that "
                     "launches the app — the rest are usually helpers or "
                     "uninstallers.")
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        self._list = LeftDoubleClickList()
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.itemDoubleClicked.connect(lambda *_: self._accept())
        layout.addWidget(self._list)

        # Filtering is heuristic and can hide the real target alongside the
        # noise (e.g. a launch exe whose name happens to contain "service").
        # This toggle reveals everything the diff found, unfiltered, so
        # filtering hard is safe rather than a gamble.
        self._show_all_cb = NAGOCheckBox("Show all detected executables")
        self._show_all_cb.setChecked(len(self._cands) != len(self._all_cands) and not self._cands)
        self._show_all_cb.toggled.connect(self._repopulate)
        if len(self._all_cands) > len(self._cands):
            layout.addWidget(self._show_all_cb)
        self._repopulate()

        dlg_btns = QHBoxLayout()
        dlg_btns.setSpacing(8)
        cancel = QPushButton("  Skip")
        cancel.setIcon(ph_icon("x", 18))
        cancel.setIconSize(QSize(18, 18))
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("  Use this exe")
        ok.setIcon(ph_icon("check", 18))
        ok.setIconSize(QSize(18, 18))
        ok.setObjectName("primary")
        ok.clicked.connect(self._accept)
        dlg_btns.addStretch()
        dlg_btns.addWidget(cancel)
        dlg_btns.addWidget(ok)
        layout.addLayout(dlg_btns)

        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)

        # Restore the saved dialog size, falling back to a sensible default.
        # Wrapped so a corrupt/hand-edited config.json can never break the dialog.
        _saved = load_config().get("installed_exe_picker", {})
        try:
            w = int(_saved.get("width", 0))
            h = int(_saved.get("height", 0))
        except (ValueError, TypeError):
            w = h = 0
        if w >= self._min_w and h >= self._min_h:
            self.resize(w, h)
        else:
            self.resize(self._min_w, 420 + self._SHADOW * 2)

    def _repopulate(self):
        self._list.clear()
        src = self._all_cands if self._show_all_cb.isChecked() else self._cands
        self._active = list(src)
        for c in self._active:
            disp = c
            try:
                disp = str(Path(c).relative_to(self._prefix_dc))
            except ValueError:
                pass
            self._list.addItem(disp)
        if self._active:
            self._list.setCurrentRow(0)

    def _accept(self):
        r = self._list.currentRow()
        if 0 <= r < len(self._active):
            self.selected = self._active[r]
        self.accept()

    def done(self, r):
        # Persist the current size on every close path (Use this exe / Skip / Esc).
        # merge_save_config rather than load->mutate->save_config: it can't
        # clobber an unrelated setting written between the read and the write.
        try:
            merge_save_config({"installed_exe_picker": {
                "width": self.width(), "height": self.height()
            }})
        except Exception as e:
            _NAGOLog.session(f"[warn] could not save exe-picker dialog size: {e}")
        super().done(r)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Park the grip at the dialogRoot's inner bottom-right corner, just
        # inside the shadow margin. Without this it sits at (0, 0), over the
        # title, with a resize cursor in the wrong corner.
        if hasattr(self, "_grip"):
            s = self._SHADOW
            self._grip.move(
                self.width()  - s - self._grip.width(),
                self.height() - s - self._grip.height(),
            )
            self._grip.raise_()
