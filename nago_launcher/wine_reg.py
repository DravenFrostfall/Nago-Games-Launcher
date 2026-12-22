"""Wine registry edits (per-tool DPI scaling) and Wine service process tracking."""

import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from .config import get_setting
from .common import NAGO_HOME
from .logs import _NAGOLog
from .prefix import _norm_prefix_path, iter_wine_prefixes
from .programs import windows_image
from .display import _display_probe


def _primary_scale_factor() -> float:
    """Return the desktop's real scale factor for the primary output (e.g.
    1.25), reading each DE's native source. Covers KDE and GNOME with a Qt
    fallback for everything else.

    Qt's QScreen.devicePixelRatio() rounds fractional scales to the nearest
    integer (1.25 → 2.0), so it can't be trusted for fractional scaling. The
    per-DE tools below report the true fractional value instead. Each layer
    degrades to the next if its tool is missing or its parse fails, so any
    system still gets *something* rather than crashing.

    Returns 1.0 if nothing can be determined."""
    desktop  = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    is_kde   = "kde" in desktop or "plasma" in desktop
    is_gnome = "gnome" in desktop or "unity" in desktop

    # ── KDE / Plasma → kscreen-doctor (verified) ──────────────────────────────
    if (is_kde or (not is_gnome)) and shutil.which("kscreen-doctor"):
        try:
            _raw = _display_probe(["kscreen-doctor", "-o"],
                                  strip_ansi=True, no_color=True)
            # (priority, scale) per enabled+connected output
            _cands: list[tuple[int, float]] = []
            for _blk in re.split(r"(?=\bOutput:\s*\d+\b)", _raw):
                _blk = _blk.strip()
                if not _blk:
                    continue
                if "enabled" not in _blk.lower() or "connected" not in _blk.lower():
                    continue
                _pm = re.search(r"priority\s+(\d+)", _blk, re.IGNORECASE)
                _prio = int(_pm.group(1)) if _pm else 99
                _sm = re.search(r"Scale:\s*([\d.]+)", _blk, re.IGNORECASE)
                if _sm:
                    _cands.append((_prio, float(_sm.group(1))))
            if _cands:
                _cands.sort()  # lowest priority = primary
                _scale = _cands[0][1]
                if _scale > 0:
                    return _scale
        except Exception:
            pass

    # ── GNOME → gsettings text-scaling-factor (UNVERIFIED on real hardware) ────
    # text-scaling-factor is the universal GNOME knob, present on every GNOME
    # install, and reports the true fractional value (1.25, 1.5...). It drives
    # UI element size. The 125%-slider display scale lives in a harder-to-read
    # experimental dconf key; this is the clean readable one. Written from the
    # documented gsettings schema, not tested on a live GNOME box.
    if is_gnome and shutil.which("gsettings"):
        try:
            _r = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface",
                 "text-scaling-factor"],
                capture_output=True, text=True, timeout=3,
            )
            _m = re.search(r"([\d.]+)", _r.stdout)
            if _m:
                _scale = float(_m.group(1))
                if _scale > 0:
                    return _scale
        except Exception:
            pass

    # ── Fallback: Qt's fractional dpr (last resort) ───────────────────────────
    screen = QApplication.primaryScreen()
    if screen:
        try:
            _dpr = screen.devicePixelRatioF()
            if _dpr > 0:
                return _dpr
        except Exception:
            pass
    return 1.0


def _installer_dpi() -> int:
    """Return the Wine LogPixels value for the installer's screen DPI.

    Wine's baseline DPI is 96. Scale it by the desktop's real scale factor
    (_primary_scale_factor — kscreen-doctor on KDE, gsettings on GNOME, Qt
    fallback elsewhere) so the installer matches what the user actually set
    their desktop to. e.g. 125% → 96 × 1.25 = 120.

    Multi-monitor caveat: Wine stores one DPI per prefix, but monitors can
    have different scales. This uses the primary monitor's scale and accepts
    a secondary monitor may not match — unavoidable with a single registry
    value. Always returns a usable int; never raises."""
    return int(round(96 * _primary_scale_factor()))


def _run_reg_tool(cmd: list, env: dict, on_proc=None, timeout: float = 900) -> bool:
    """Run one umu/wine registry command; True on exit code 0. on_proc gets
    the Popen right after it starts, so a caller can kill it (the Run in
    Prefix Stop button). No 30s cap any more: on a brand-new prefix this is
    the run that BUILDS the prefix (and may first download a Proton build),
    and timing out used to kill that half-way."""
    try:
        proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                start_new_session=True)  # output → Terminal tab
    except Exception:
        return False
    if on_proc is not None:
        try:
            on_proc(proc)
        except Exception:
            pass
    try:
        return proc.wait(timeout=timeout) == 0
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
        return False


def _write_dpi_reg_file(dpi: int, win_exe_path: str = "",
                        font: str = "Arial") -> "Path | None":
    """A small .reg file setting LogPixels (both keys) — and, for System Wine,
    the exe's HIGHDPIAWARE flag — for ONE `reg import` (one Wine start).
    Lives in NAGO's data folder, which umu's sandbox sees through $HOME.
    The caller removes it. None on any error."""
    try:
        _tmp_dir = NAGO_HOME / "tmp"
        _tmp_dir.mkdir(parents=True, exist_ok=True)
        _reg = _tmp_dir / f"dpi-{os.getpid()}-{int(time.time() * 1000)}.reg"
        txt = "REGEDIT4\r\n"
        last = None
        for key, name, rhs in _scale_values(dpi, win_exe_path, font):
            if key != last:
                txt += f"\r\n[HKEY_CURRENT_USER\\{key}]\r\n"
                last = key
            _n = name.replace("\\", "\\\\").replace('"', '\\"')
            txt += f'"{_n}"={rhs}\r\n'
        _reg.write_text(txt, encoding="utf-8")
        return _reg
    except Exception:
        return None


def _wine_path(p: Path) -> str:
    return "Z:" + str(p).replace("/", "\\")


def _set_prefix_dpi(umu_bin: str, env: dict, dpi: int, on_proc=None,
                    font: str = "Arial") -> bool:
    """Write LogPixels=<dpi> into the prefix via umu/Proton's (or System
    Wine's) own reg tool. Wine reads DPI from TWO registry locations and both
    must be set: HKCU\\Control Panel\\Desktop (UI scaling) and
    HKCU\\Software\\Wine\\Fonts (font rendering).

    One `reg import` of a small .reg file sets both in a single umu start —
    every umu-run is a full runtime + Proton + wineserver start-up, and the
    old pair of `reg add` calls paid for two. Falls back to the two `reg add`
    calls if the import fails. Blocking: call it from a worker thread, never
    the UI thread. The .reg file lives in NAGO's own data folder (shared with
    umu's sandbox through $HOME) and is removed afterwards."""
    _reg = _write_dpi_reg_file(dpi, font=font)
    if _reg is not None:
        try:
            if _run_reg_tool([umu_bin, "reg", "import", _wine_path(_reg)], env, on_proc):
                return True
        finally:
            try:
                _reg.unlink()
            except Exception:
                pass
    ok = True
    for key in (r"HKEY_CURRENT_USER\Control Panel\Desktop",
                r"HKEY_CURRENT_USER\Software\Wine\Fonts"):
        ok = _run_reg_tool([umu_bin, "reg", "add", key, "/v", "LogPixels",
                            "/t", "REG_DWORD", "/d", str(dpi), "/f"],
                           env, on_proc) and ok
    return ok


def _restore_prefix_dpi(umu_bin: str, env: dict, win_exe_path: str = "",
                        originals: "dict | None" = None) -> bool:
    """Undo _set_prefix_dpi through the reg tool (used when the prefix is
    busy and user.reg can't be edited directly). Puts back the value each
    key had before NAGO changed it (originals, from _dpi_claim), or deletes
    it when there was none — deleting unconditionally used to wipe a DPI you
    had set yourself in winecfg on a prefix a scaled tool shares.
    win_exe_path: also undo the AppCompatFlags\\Layers entry for that exe
    (System Wine's HIGHDPIAWARE flag). Report failure so the recovery record survives."""
    originals = originals or {}

    ok = True

    def _put(key_rel: str, name: str, add_args: "list | None"):
        full = "HKEY_CURRENT_USER\\" + key_rel
        cmd = ([umu_bin, "reg", "add", full, "/v", name, *add_args, "/f"] if add_args
               else [umu_bin, "reg", "delete", full, "/v", name, "/f"])
        try:
            return subprocess.run(cmd, env=env, capture_output=True, timeout=60).returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            _NAGOLog.session(f"[warn] DPI restore command failed: {type(exc).__name__}")
            return False

    for key, name, _rhs in _scale_values(0, win_exe_path):
        prev = originals.get((key.lower(), name.lower())) or ""
        m = re.match(r"dword:([0-9a-fA-F]{1,8})$", prev)
        q = re.match(r'^"(.*)"$', prev)
        ok = _put(key, name, ["/t", "REG_DWORD", "/d", str(int(m.group(1), 16))] if m else
             ["/t", "REG_SZ", "/d", q.group(1)] if q else None) and ok
    return ok


# ── Direct registry-file DPI writes ─────────────────────────────────────────
# Tool UI Scale used to go through `umu-run reg add` (twice) before the tool and
# `umu-run reg delete` (twice) after it. Every umu-run is a full startup —
# runtime check, container, Proton, wineserver — and under umu's default
# waitforexitandrun each one also waits out the previous call's lingering
# wineserver. That made every scaled tool pay for three umu startups instead of
# one. Wine keeps HKCU in <prefix>/user.reg and reads it when its wineserver
# starts, so while NOTHING is running in the prefix the same values can be
# written straight into that file in milliseconds. While something IS running,
# the wineserver owns the registry (it rewrites user.reg from memory when it
# exits) and the umu path above is still used.
_REG_EDIT_LOCK = threading.RLock()
# Per-prefix generation, bumped by every scaled launch. A pending restore whose
# generation is stale belongs to an earlier run that a newer scaled launch has
# superseded, so it stands down instead of deleting the newer run's values.
_DPI_RESTORE_GEN: dict = {}
_DPI_REG_KEYS = (r"Control Panel\Desktop", r"Software\Wine\Fonts")
# Readable text for the scaled run: Windows UI fonts a prefix lacks (Wine
# falls back to a Times-like serif for them) stand in as Arial — Proton's
# Liberation Sans, hinted for classic Windows text drawing — or, in a prefix
# without Arial, Inter (NAGO's own font, copied in once and left there).
# Greyscale smoothing on. Stand-ins and smoothing only for the run. Wine only
# uses a stand-in when the original font is missing, so a prefix that has
# the real font keeps it.
_FONT_REPL_KEY = r"Software\Wine\Fonts\Replacements"
_FONT_STANDINS = ("Segoe UI", "Verdana", "Tahoma", "MS Sans Serif",
                  "Microsoft Sans Serif", "MS Shell Dlg", "MS Shell Dlg 2")
_FONT_FILES = (("Inter-Regular.ttf", "nago-Inter-Regular.ttf"),
               ("Inter-Bold.ttf", "nago-Inter-Bold.ttf"))
_APPCOMPAT_LAYERS_KEY = (r"Software\Microsoft\Windows NT\CurrentVersion"
                         r"\AppCompatFlags\Layers")
_REG_HEADER_RE = re.compile(r'^\[(.*)\]\s*(\d+)?\s*$')
_REG_VALNAME_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"=')


def _scale_values(dpi: int, win_exe_path: str = "", font: str = "Arial") -> list:
    """Every (key, value name, rhs) a scaled run sets — the one list the
    write, the claim, the restore and the crash note all use. font: what
    the stand-ins point to (_standin_font)."""
    v = [(k, "LogPixels", f"dword:{int(dpi):08x}") for k in _DPI_REG_KEYS]
    v += [(r"Control Panel\Desktop", "FontSmoothing", '"2"'),
          (r"Control Panel\Desktop", "FontSmoothingType", "dword:00000001")]
    v += [(_FONT_REPL_KEY, f, f'"{font}"') for f in _FONT_STANDINS]
    if win_exe_path:
        v.append((_APPCOMPAT_LAYERS_KEY, win_exe_path, '"~ HIGHDPIAWARE"'))
    return v


def _prefix_fonts_dir(pfx: str) -> "Path | None":
    reg = _user_reg_path(pfx) if pfx else None
    return (reg.parent / "drive_c" / "windows" / "Fonts") if reg is not None else None


def _standin_font(pfx: str, native_wine: bool = False) -> str:
    """Arial when the prefix has it — Proton puts its Arial (Liberation Sans,
    hinted and metric-matched for classic Windows text drawing) in the
    prefix's fonts folder. Inter otherwise, so text never falls back to the
    serif. A prefix not built yet: Proton's will have Arial, System Wine's
    may not."""
    d = _prefix_fonts_dir(pfx)
    if d is None or not d.is_dir():
        return "Inter" if native_wine else "Arial"
    try:
        if any(f.name.lower() == "arial.ttf" and f.exists() for f in d.iterdir()):
            return "Arial"
    except Exception:
        pass
    return "Inter"


def _install_run_fonts(pfx: str) -> bool:
    """Copy Inter (Regular + Bold) into the prefix's Windows fonts folder,
    once — later runs find them there. Wine loads every font in that folder
    at start-up."""
    try:
        from .assets import _nago_asset   # late import: assets pulls in Qt bits
        d = _prefix_fonts_dir(pfx)
        if d is None or not d.parent.is_dir():
            return False
        d.mkdir(exist_ok=True)
        for src, dst in _FONT_FILES:
            if not (d / dst).is_file():
                shutil.copyfile(_nago_asset("assets", src), d / dst)
        return True
    except Exception:
        return False


def _drop_empty_key(pfx: str, key: str) -> None:
    """Remove a key's section from user.reg when it holds no values (only
    its header and #time line) — what the stand-ins leave behind once their
    values are deleted. Caller holds _REG_EDIT_LOCK with the prefix idle."""
    path = _user_reg_path(pfx)
    ekey = _reg_escape(key)
    if path is None or ekey is None:
        return
    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
        lines = text.split("\n")
        for i, ln in enumerate(lines):
            m = _REG_HEADER_RE.match(ln) if ln.startswith("[") else None
            if not (m and m.group(1).lower() == ekey.lower()):
                continue
            j = i + 1
            while j < len(lines) and not lines[j].startswith("["):
                j += 1
            body = [x for x in lines[i + 1:j] if x.strip() and not x.startswith("#")]
            if body:
                return
            del lines[i:j]
            if i > 0 and lines[i - 1] != "":
                lines.insert(i, "")        # keep the blank line between keys
            tmp = path.with_name(".user.reg.nago-tmp")
            tmp.write_bytes("\n".join(lines).encode("utf-8", "surrogateescape"))
            try:
                shutil.copymode(path, tmp)
            except Exception:
                pass
            os.replace(tmp, path)
            return
    except Exception:
        pass


def _prefix_busy(pfx: str) -> bool:
    """True when any process is running in this prefix, wineserver included.
    Matches WINEPREFIX by normalised path, so umu/Proton's '<prefix>/pfx' form
    (what Proton hands its wine processes) counts the same as '<prefix>'.
    Fails safe: an unreadable /proc reports busy, which only means the slower
    umu path gets used."""
    if not pfx:
        return True
    want = _norm_prefix_path(pfx)
    try:
        return any(path == want for _, path in iter_wine_prefixes(skip_pid=str(os.getpid())))
    except OSError:
        return True


def _only_launchers_in(pfx: str) -> bool:
    """No game or other program runs here: at most store launchers, their
    helpers and Windows services. Raises OSError when that can't be checked."""
    from .programs import is_helper
    key = _norm_prefix_path(pfx)
    rows = _wine_procs_by_prefix({key}, strict=True).get(key, [])
    others = [path for _, path in rows if not is_helper(path)]
    return not others or set(others) <= set(_prefix_service_images(key))


def _reg_escape(s: str):
    """Escape a key path or value name the way Wine writes it in .reg files.
    Returns None for anything outside printable ASCII — Wine's \\x escaping of
    those isn't worth reproducing here; callers fall back to umu instead."""
    if any(ord(c) < 32 or ord(c) > 126 for c in s):
        return None
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _user_reg_path(pfx: str) -> "Path | None":
    """The prefix's HKCU registry file, or None when it's ambiguous.
    umu prefixes make <prefix>/pfx a symlink to '.', so both spellings are
    one file. A prefix carried over from Steam/Heroic can have a REAL pfx/
    folder, which is where Proton keeps its registry; System Wine would use
    the top level. Only one present → that's the one. Both present with a
    real pfx/ → ambiguous, None (callers use the umu path instead)."""
    top, sub = Path(pfx) / "user.reg", Path(pfx) / "pfx" / "user.reg"
    real_sub = (Path(pfx) / "pfx").is_dir() and not (Path(pfx) / "pfx").is_symlink()
    if real_sub and sub.is_file():
        return None if top.is_file() else sub
    return top


def _user_reg_read(pfx: str, pairs, *, strict=False) -> dict:
    """Current values in <pfx>/user.reg for (key, value_name) pairs, as the
    text after '=' ('dword:00000078', '"~ HIGHDPIAWARE"'); None for a value
    that isn't set (or a multi-line one NAGO won't round-trip). Keys are
    returned lower-cased: {(key.lower(), name.lower()): rhs_or_None}."""
    out = {(k.lower(), n.lower()): None for k, n in pairs}
    path = _user_reg_path(pfx) if pfx else None
    if path is None or not path.is_file():
        if strict:
            raise OSError("Wine registry unavailable or ambiguous")
        return out
    try:
        lines = path.read_bytes().decode("utf-8", "surrogateescape").split("\n")
    except OSError:
        if strict:
            raise
        return out
    want_keys = {}
    for k, n in pairs:
        ek, en = _reg_escape(k), _reg_escape(n)
        if ek is not None and en is not None:
            want_keys.setdefault(ek.lower(), {})[en.lower()] = (k.lower(), n.lower())
    cur = None
    for ln in lines:
        if ln.startswith("["):
            m = _REG_HEADER_RE.match(ln)
            cur = want_keys.get(m.group(1).lower()) if m else None
            continue
        if cur is None:
            continue
        m = _REG_VALNAME_RE.match(ln)
        if m and m.group(1).lower() in cur:
            rhs = ln[m.end():]
            if not rhs.rstrip().endswith("\\"):
                out[cur[m.group(1).lower()]] = rhs.strip()
    return out


def _user_reg_edit(pfx: str, edits) -> str:
    """Set or delete values in <pfx>/user.reg (HKCU).

    edits: (key, value_name, rhs) tuples. rhs is the text after '=' as Wine
    writes it ('dword:00000078', '"~ HIGHDPIAWARE"'), or None to delete.
    Returns 'written', 'unchanged', or '' when the file can't be edited safely
    (missing, not a Wine v2 registry, unescapable name, I/O error) — '' means
    the caller should use the umu path. Never raises. The caller must have
    checked _prefix_busy(): a live wineserver would overwrite this edit.
    Written via a temp file + os.replace, so a crash mid-write can't leave a
    truncated registry behind."""
    path = _user_reg_path(pfx)
    if path is None:
        return ""
    with _REG_EDIT_LOCK:
        try:
            if not path.is_file():
                return ""
            text = path.read_bytes().decode("utf-8", "surrogateescape")
        except Exception:
            return ""
        if not text.startswith("WINE REGISTRY Version 2"):
            return ""
        lines = text.split("\n")
        changed = False
        for key, name, rhs in edits:
            ekey, ename = _reg_escape(key), _reg_escape(name)
            if ekey is None or ename is None:
                return ""
            # Locate the key's section: header line to the next header.
            start = end = -1
            for i, ln in enumerate(lines):
                if not ln.startswith("["):
                    continue
                if start != -1:
                    end = i
                    break
                m = _REG_HEADER_RE.match(ln)
                if m and m.group(1).lower() == ekey.lower():
                    start = i
            if start != -1 and end == -1:
                end = len(lines)
            # Locate the value inside it (plus any '\'-continued lines).
            vstart = vend = -1
            if start != -1:
                for i in range(start + 1, end):
                    m = _REG_VALNAME_RE.match(lines[i])
                    if m and m.group(1).lower() == ename.lower():
                        vstart = vend = i
                        while vend + 1 < end and lines[vend].rstrip().endswith("\\"):
                            vend += 1
                        break
            new_line = f'"{ename}"={rhs}' if rhs is not None else None
            if rhs is None:
                if vstart != -1:
                    del lines[vstart:vend + 1]
                    changed = True
            elif vstart != -1:
                if vstart == vend and lines[vstart] == new_line:
                    continue
                lines[vstart:vend + 1] = [new_line]
                changed = True
            elif start != -1:
                ins = end
                while ins > start + 1 and lines[ins - 1].strip() == "":
                    ins -= 1
                lines.insert(ins, new_line)
                changed = True
            else:
                while lines and lines[-1] == "":
                    lines.pop()
                now = int(time.time())
                lines += ["", f"[{ekey}] {now}",
                          f"#time={(now + 11644473600) * 10_000_000:x}",
                          new_line, ""]
                changed = True
        if not changed:
            return "unchanged"
        out = "\n".join(lines)
        if not out.endswith("\n"):
            out += "\n"
        tmp = path.with_name(".user.reg.nago-tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(out.encode("utf-8", "surrogateescape"))
                f.flush()
                os.fsync(f.fileno())
            try:
                shutil.copymode(path, tmp)
            except Exception:
                pass
            os.replace(tmp, path)
        except Exception as e:
            _NAGOLog.session(f"[warn] user.reg edit failed for {pfx}: {e}")
            try:
                tmp.unlink()
            except Exception:
                pass
            return ""
        return "written"


# Per-prefix values the DPI keys had BEFORE the first outstanding scaled run
# changed them: {norm prefix: {(key_lower, name_lower): rhs_or_None}}.
# Captured once while no scaled run is pending (so a second overlapping run
# can't record the first run's override as "original"), consumed by the
# restore that finally runs.
_DPI_ORIGINALS: dict = {}


def _dpi_claim(pfx: str, win_exe_path: str = "", dpi: int = 0,
               font: str = "Arial") -> int:
    """Start a new scaled run in pfx; returns its restore generation. Also
    records what the values looked like before NAGO touched them, so the
    restore puts your own winecfg DPI back instead of deleting it. With dpi,
    the run is also noted on disk (_pending_add) so a crash mid-run gets
    cleaned up at the next start."""
    key = _norm_prefix_path(pfx) if pfx else ""
    pairs = [(k, n) for k, n, _r in _scale_values(0, win_exe_path)]
    with _REG_EDIT_LOCK:
        gen = _DPI_RESTORE_GEN.get(key, 0) + 1
        _DPI_RESTORE_GEN[key] = gen
        if pfx:
            have = _DPI_ORIGINALS.setdefault(key, {})
            missing = [(k, n) for k, n in pairs if (k.lower(), n.lower()) not in have]
            if missing:
                try:
                    have.update(_user_reg_read(pfx, missing))
                except Exception:
                    have.update({(k.lower(), n.lower()): None for k, n in missing})
            if dpi:
                _pending_add(pfx, dpi, win_exe_path, have, font)
    return gen


def _apply_tool_dpi_direct(pfx: str, dpi: int, win_exe_path: str = "",
                           font: str = "Arial") -> str:
    """Write the Tool UI Scale values straight into user.reg when the prefix
    is idle. Returns 'written' / 'unchanged', or '' when the umu path must be
    used instead (prefix busy, no user.reg yet on a never-run prefix, odd
    exe path)."""
    if not pfx:
        return ""
    with _REG_EDIT_LOCK:
        if _prefix_busy(pfx):
            return ""
        res = _user_reg_edit(pfx, _scale_values(dpi, win_exe_path, font))
        if res and font == "Inter":
            _install_run_fonts(pfx)
        return res


# ── Global "Program scaling" rule (Settings › Wine & Proton) ────────────────
# One setting for everything NAGO runs in a prefix that isn't a game: Run in
# prefix, installers (Add Game / Add Utility) and Utility launches. Games are
# never scaled — this code isn't on the game launch path at all.
_NEVER_SCALE_EXES = {"winecfg.exe"}   # where you set a prefix's DPI yourself


def _scale_dpi() -> int:
    """The DPI the Settings rule asks for: 0 = Off. 'auto' (the default)
    follows the desktop's scale; a number is a fixed DPI."""
    try:
        v = str(get_setting("prefix_scale")).strip().lower()
    except Exception:
        v = "auto"
    if v == "off":
        return 0
    if v.isdigit():
        return int(v)
    return _installer_dpi()


def _scale_skip_reason(pfx: str, dpi: int, exe_path: str = "") -> str:
    """Why this run won't be scaled, or '' when it will."""
    if dpi <= 0:
        return "off in Settings"
    if dpi <= 96:
        return "display is at 100% — nothing to change"
    if exe_path and Path(exe_path).name.lower() in _NEVER_SCALE_EXES:
        return "winecfg is never scaled"
    _reg = _user_reg_path(pfx) if pfx else None
    if _reg is not None and _reg.is_file():
        try:
            cur = _user_reg_read(pfx, [(k, "LogPixels") for k in _DPI_REG_KEYS])
        except Exception:
            cur = {}
        # 96 is Wine's normal size: winecfg writes it even when you never
        # changed anything, and it may come with a new prefix. Only a value
        # other than 96 counts as a DPI you chose yourself.
        _own = [v for v in cur.values()
                if v and v.strip().lower() != "dword:00000060"]
        if _own:
            return "prefix has its own DPI (set in winecfg) — left as is"
    return ""


def _prefix_run_scale(pfx: str, exe_path: str = "", game_exe: str = "",
                      peers_running=(), native_wine: bool = False):
    """Run in prefix / installer runs: apply the Settings rule for this run.
    Returns (gen, worker_dpi, note):
      gen        — restore generation; None = nothing claimed, no restore
      worker_dpi — >0 when the prefix is busy or brand new: the run's worker
                   writes it through Wine's reg tool before starting the file
      note       — one log line
    Skipped: Off / 100%, winecfg, the game's own exe, a prefix with its own
    DPI, or a NAGO game/Utility already running in the prefix (it would carry
    on with the old DPI and a game started meanwhile would pick up the new)."""
    dpi = _scale_dpi()
    why = _scale_skip_reason(pfx, dpi, exe_path)
    if not why and exe_path and game_exe:
        try:
            if Path(exe_path).resolve() == Path(game_exe).resolve():
                why = "that's the game itself — games are never scaled"
        except Exception:
            pass
    if not why and peers_running:
        why = f"{', '.join(peers_running)} is running in this prefix"
    if why:
        return None, 0, f"Scale: {why}"
    font = _standin_font(pfx, native_wine)
    gen = _dpi_claim(pfx, dpi=dpi, font=font)
    if _apply_tool_dpi_direct(pfx, dpi, font=font):
        return gen, 0, f"Scale ON — LogPixels={dpi}, text: {font} (for this run)"
    # Busy (usually Wine still shutting down) or brand new: the run's worker
    # sorts it out off the UI thread — see _scale_in_worker.
    return gen, dpi, ""


def _wait_idle(pfx: str, secs: float = 5.0) -> bool:
    """Wait (blocking — worker threads only) for the prefix to go quiet.
    Wine's background process lingers ~3 s after the last program closes."""
    deadline = time.monotonic() + secs
    while _prefix_busy(pfx):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)
    return True


def _scale_in_worker(umu_bin: str, env: dict, pfx: str, dpi: int,
                     on_proc=None, log=None, native_wine: bool = False) -> bool:
    """The part of a scaled run that may wait or start Wine, on the run's
    worker thread. Wine is only started for a prefix with no registry file
    yet (brand new — Proton has to build it first) or a Steam/Heroic one with
    two registries; a busy prefix is waited on for up to 5 s, then skipped,
    never changed under whatever is running there."""
    log = log or (lambda _m: None)
    font = _standin_font(pfx, native_wine)    # same answer _prefix_run_scale got
    reg = _user_reg_path(pfx) if pfx else None
    if reg is not None and reg.is_file():
        if _wait_idle(pfx) and _apply_tool_dpi_direct(pfx, dpi, font=font):
            log(f"[run-in-prefix] Scale ON — LogPixels={dpi}, text: {font} (for this run)")
            return True
        log("[run-in-prefix] Scale: prefix still in use after 5 s — runs at its current size")
        return False
    if reg is None and pfx and (Path(pfx) / "user.reg").is_file() and not _wait_idle(pfx):
        log("[run-in-prefix] Scale: prefix still in use after 5 s — runs at its current size")
        return False
    log(f"[run-in-prefix] Scale — setting Wine LogPixels={dpi} "
        f"(a new prefix is built first — this can take a moment)")
    ok = _set_prefix_dpi(umu_bin, env, dpi, on_proc=on_proc, font=font)
    if ok and font == "Inter":
        _install_run_fonts(pfx)      # the prefix exists now
    log(f"[run-in-prefix] Scale ON — LogPixels={dpi}, text: {font} (for this run)" if ok else
        "[run-in-prefix] Scale: reg write failed — running at default DPI")
    return ok


# ── Crash-proofing: scaled runs noted on disk ───────────────────────────────
# A scaled run's "before" values live in _DPI_ORIGINALS, i.e. in memory. If
# NAGO died mid-run the bigger DPI stayed in that prefix. Each claim is noted
# in this small file and dropped when its restore succeeds; the next start
# (restore_stale_dpi) puts back whatever a crash left behind.
_PENDING_PATH = NAGO_HOME / "dpi-pending.json"


def _pending_load() -> dict | None:
    try:
        import json
        d = json.loads(_PENDING_PATH.read_text())
        if not isinstance(d, dict):
            raise ValueError("Invalid DPI recovery record")
        return d
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        # Unreadable for good (a half-written file after a power cut). Keep it
        # for a look by hand, then start a fresh record: returning None here
        # forever meant no later DPI change was ever recorded again.
        bad = _PENDING_PATH.with_name(f"{_PENDING_PATH.name}.bad-{int(time.time())}")
        try:
            os.replace(_PENDING_PATH, bad)
        except OSError as mv:
            _NAGOLog.session(f"[warn] Cannot read DPI recovery record ({exc}) "
                             f"or move it aside ({mv})")
            return None
        _NAGOLog.session(f"[warn] DPI recovery record was unreadable ({exc}); "
                         f"kept as {bad.name}, starting a new one")
        return {}
    except OSError as exc:
        # Possibly passing (permissions, a busy disk): leave the file alone.
        _NAGOLog.session(f"[warn] Cannot read DPI recovery record: {exc}")
        return None


def _pending_save(d: dict) -> None:
    import json
    try:
        if not d:
            _PENDING_PATH.unlink(missing_ok=True)
            return
        _PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PENDING_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, _PENDING_PATH)
    except (OSError, ValueError, TypeError) as exc:
        _NAGOLog.session(f"[warn] DPI recovery record could not be saved: {exc}")


def _pending_add(pfx: str, dpi: int, win_exe_path: str, originals: dict,
                 font: str = "Arial") -> None:
    """Called under _REG_EDIT_LOCK. Keeps the FIRST note for a prefix: a second
    overlapping run must not record the first run's DPI as the original."""
    key = _norm_prefix_path(pfx)
    d = _pending_load()
    if d is None or key in d:
        return
    pairs = [[k, n, r, originals.get((k.lower(), n.lower()))]
             for k, n, r in _scale_values(dpi, win_exe_path, font)]
    d[key] = {"pfx": pfx, "pairs": pairs}
    _pending_save(d)


def _pending_drop(pfx: str) -> None:
    key = _norm_prefix_path(pfx)
    with _REG_EDIT_LOCK:
        d = _pending_load()
        if d is not None and d.pop(key, None) is not None:
            _pending_save(d)


def restore_stale_dpi() -> None:
    """At startup: put back DPI a crashed NAGO left scaled. Only a value that
    still holds what NAGO set is restored — if you changed it in winecfg
    since, yours stays. A busy prefix is left for the next start. Runs in a
    daemon thread: a few small file reads, no Wine."""
    def _work():
        with _REG_EDIT_LOCK:
            d = _pending_load()
            if not d:
                return
            for key, ent in list(d.items()):
                try:
                    pfx = (ent or {}).get("pfx", "")
                    pairs = (ent or {}).get("pairs", [])
                    if not pfx or not Path(pfx).is_dir():
                        continue  # The drive may only be temporarily unavailable.
                    if _prefix_busy(pfx):
                        continue
                    cur = _user_reg_read(pfx, [(k, n) for k, n, _s, _o in pairs], strict=True)
                    edits = [(k, n, o) for k, n, s_, o in pairs
                             if cur.get((k.lower(), n.lower())) == s_]
                except (OSError, AttributeError, TypeError, ValueError) as exc:
                    _NAGOLog.session(f"[warn] Deferring DPI recovery: {exc}")
                    continue
                if not edits or _user_reg_edit(pfx, edits):
                    d.pop(key, None)
                    for _k in {k for k, _n, _r in _scale_values(0)}:
                        _drop_empty_key(pfx, _k)
                    if edits:
                        _NAGOLog.session(f"tool DPI       restored after an "
                                         f"unclean exit ({pfx})")
            _pending_save(d)
    threading.Thread(target=_work, daemon=True).start()


def _restore_tool_dpi(reg_bin: str, env: dict, win_exe_path: str = "",
                      pfx: str = "", gen=None, log_fn=None) -> None:
    """Undo a Tool UI Scale override after the run ends. Blocking — run it on
    a daemon thread.

    Waits (up to 30s) for the prefix to go idle — the wineserver lingers a
    few seconds after its last program exits and rewrites user.reg on the way
    out — then deletes the values directly. Stands down if a newer scaled run
    claimed the prefix meanwhile. Still busy after 30s (a game sharing the
    prefix is running) → falls back to _restore_prefix_dpi via umu, which is
    what always ran before. log_fn: which log buffer to write to (default the
    launch log; Run in Prefix passes its own)."""
    log = log_fn or _NAGOLog.launch
    pfx = pfx or (env or {}).get("WINEPREFIX", "")
    key = _norm_prefix_path(pfx) if pfx else ""
    with _REG_EDIT_LOCK:
        originals = dict(_DPI_ORIGINALS.get(key, {}))
    # Each value goes back to what it was before NAGO's first override
    # (None → delete, i.e. Wine's default). Deleting outright used to wipe a
    # DPI you had set yourself in winecfg for a prefix a scaled tool shares.
    edits = [(k, n, originals.get((k.lower(), n.lower())))
             for k, n, _r in _scale_values(0, win_exe_path)]
    _what = ("your previous value" if any(e[2] for e in edits[:2]) else "Wine's default")
    deadline = time.monotonic() + 30
    while pfx:
        with _REG_EDIT_LOCK:
            if gen is not None and _DPI_RESTORE_GEN.get(key) != gen:
                log(f"tool DPI       restore skipped — a newer scaled run "
                    f"owns {pfx}")
                return
            if not _prefix_busy(pfx):
                if _user_reg_edit(pfx, edits):
                    _DPI_ORIGINALS.pop(key, None)
                    _pending_drop(pfx)
                    for _k in {k for k, _n, _r in _scale_values(0)}:
                        _drop_empty_key(pfx, _k)
                    log(f"tool DPI       restored to {_what} in user.reg ({pfx})")
                    return
                break
        if time.monotonic() > deadline:
            break
        time.sleep(0.5)
    if gen is not None and _DPI_RESTORE_GEN.get(key) != gen:
        return
    if reg_bin:
        if not _restore_prefix_dpi(reg_bin, env, win_exe_path, originals):
            log("[warn] tool DPI restore incomplete. Keeping recovery data for retry.")
            return
        with _REG_EDIT_LOCK:
            if _DPI_RESTORE_GEN.get(key) == gen or gen is None:
                _DPI_ORIGINALS.pop(key, None)
                _pending_drop(pfx)
        log(f"tool DPI       restored to {_what} via reg tool (prefix still busy "
            "or user.reg not editable)")


# ── Leftover Windows services after an app quits ────────────────────────────
# Some apps install a Windows service that outlives them (GOG Galaxy's
# GalaxyCommunication.exe is the case that prompted this). Under Wine the
# service keeps the prefix's wineserver alive, and umu's waitforexitandrun
# waits for the wineserver, so NAGO saw the app as "still running" for a
# minute or two after it closed, and the next launch into that prefix queued
# behind it. The watcher below ends such leftovers once nothing but
# registered services (and Wine's own C:\windows processes) is left.
# Opt-out: NAGO_KEEP_SERVICES=1 in the entry's or the global env vars.
_SVC_GRACE_S = 6      # app gone, only services left for this long → end them
_SVC_HANDOFF_GRACE_S = 45  # same, while a store stub's client may still appear
_SVC_KILL_AFTER_S = 4  # still alive this long after SIGTERM → SIGKILL
_SVC_IMAGEPATH_RE = re.compile(r'^"ImagePath"=(?:str\(2\):)?"(.*)"\s*$', re.IGNORECASE)
_svc_imagepath_cache: dict = {}   # system.reg path -> (mtime, frozenset)


def _wine_procs_by_prefix(prefixes, *, strict=False) -> dict:
    """One /proc pass: {normalised prefix: [(pid, windows_path_lower), ...]}
    for every Windows process (argv[0] like 'C:\\...') whose WINEPREFIX is one
    of `prefixes`. Wine's own processes under C:\\windows\\ (services.exe,
    explorer.exe, winedevice.exe, umu.exe, ...) are left out — they come and
    go with the wineserver and are never the app."""
    want = {_norm_prefix_path(p) for p in prefixes if p}
    out: dict = {w: [] for w in want}
    if not want:
        return out
    try:
        matches = [(proc, path) for proc, path in iter_wine_prefixes() if path in want]
    except OSError:
        if strict:
            raise
        return out
    for pid_dir, hit in matches:
        try:
            image = windows_image((pid_dir / "cmdline").read_bytes())
        except OSError:
            continue
        if image:
            out[hit].append((int(pid_dir.name), image))
    return out


def _prefix_service_images(pfx: str) -> frozenset:
    """Lower-cased exe paths of the Windows services registered in the prefix
    (HKLM\\System\\CurrentControlSet\\Services\\*\\ImagePath in system.reg).
    Arguments and quotes are stripped. Cached on the file's mtime. Empty on
    any read problem — the watcher then simply never acts."""
    cands = [Path(pfx) / "pfx" / "system.reg", Path(pfx) / "system.reg"]
    path = next((c for c in cands if c.is_file()), None)
    if path is None:
        return frozenset()
    try:
        mtime = path.stat().st_mtime
        hit = _svc_imagepath_cache.get(str(path))
        if hit and hit[0] == mtime:
            return hit[1]
        text = path.read_bytes().decode("utf-8", "surrogateescape")
    except Exception:
        return frozenset()
    images = set()
    for line in text.split("\n"):
        if not line.startswith('"ImagePath"='):
            continue
        m = _SVC_IMAGEPATH_RE.match(line)
        if not m:
            continue
        v = m.group(1).replace('\\"', '"').replace("\\\\", "\\").strip()
        if v.startswith('"'):
            v = v[1:].split('"', 1)[0]
        else:
            low = v.lower()
            i = low.find(".exe")
            v = v[:i + 4] if i != -1 else v.split(" ", 1)[0]
        if len(v) > 3 and v[1:3] == ":\\":
            images.add(v.lower())
    res = frozenset(images)
    _svc_imagepath_cache[str(path)] = (mtime, res)
    return res
