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

from .common import NAGO_HOME
from .logs import _NAGOLog
from .prefix import _norm_prefix_path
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
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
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


def _set_prefix_dpi(umu_bin: str, env: dict, dpi: int, on_proc=None) -> bool:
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
    try:
        _tmp_dir = NAGO_HOME / "tmp"
        _tmp_dir.mkdir(parents=True, exist_ok=True)
        _reg = _tmp_dir / f"dpi-{os.getpid()}-{int(time.time() * 1000)}.reg"
        _val = f"dword:{int(dpi):08x}"
        _reg.write_text("REGEDIT4\r\n\r\n"
                        "[HKEY_CURRENT_USER\\Control Panel\\Desktop]\r\n"
                        f'"LogPixels"={_val}\r\n\r\n'
                        "[HKEY_CURRENT_USER\\Software\\Wine\\Fonts]\r\n"
                        f'"LogPixels"={_val}\r\n', encoding="ascii")
    except Exception:
        _reg = None
    if _reg is not None:
        try:
            _win = "Z:" + str(_reg).replace("/", "\\")
            if _run_reg_tool([umu_bin, "reg", "import", _win], env, on_proc):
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
                        originals: "dict | None" = None) -> None:
    """Undo _set_prefix_dpi through the reg tool (used when the prefix is
    busy and user.reg can't be edited directly). Puts back the value each
    key had before NAGO changed it (originals, from _dpi_claim), or deletes
    it when there was none — deleting unconditionally used to wipe a DPI you
    had set yourself in winecfg on a prefix a scaled tool shares.
    win_exe_path: also undo the AppCompatFlags\\Layers entry for that exe
    (System Wine's HIGHDPIAWARE flag). Best-effort — errors swallowed."""
    originals = originals or {}

    def _put(key_rel: str, name: str, add_args: "list | None"):
        full = "HKEY_CURRENT_USER\\" + key_rel
        cmd = ([umu_bin, "reg", "add", full, "/v", name, *add_args, "/f"] if add_args
               else [umu_bin, "reg", "delete", full, "/v", name, "/f"])
        try:
            subprocess.run(cmd, env=env, capture_output=True, timeout=60)
        except Exception:
            pass

    for key in _DPI_REG_KEYS:
        prev = originals.get((key.lower(), "logpixels"))
        m = re.match(r"dword:([0-9a-fA-F]{1,8})$", prev or "")
        _put(key, "LogPixels",
             ["/t", "REG_DWORD", "/d", str(int(m.group(1), 16))] if m else None)
    if win_exe_path:
        prev = originals.get((_APPCOMPAT_LAYERS_KEY.lower(), win_exe_path.lower()))
        m = re.match(r'^"(.*)"$', prev or "")
        _put(_APPCOMPAT_LAYERS_KEY, win_exe_path,
             ["/t", "REG_SZ", "/d", m.group(1)] if m else None)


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
_APPCOMPAT_LAYERS_KEY = (r"Software\Microsoft\Windows NT\CurrentVersion"
                         r"\AppCompatFlags\Layers")
_REG_HEADER_RE = re.compile(r'^\[(.*)\]\s*(\d+)?\s*$')
_REG_VALNAME_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"=')


def _prefix_busy(pfx: str) -> bool:
    """True when any process is running in this prefix, wineserver included.
    Matches WINEPREFIX by normalised path, so umu/Proton's '<prefix>/pfx' form
    (what Proton hands its wine processes) counts the same as '<prefix>'.
    Fails safe: an unreadable /proc reports busy, which only means the slower
    umu path gets used."""
    if not pfx:
        return True
    want = _norm_prefix_path(pfx)
    me = str(os.getpid())
    try:
        pids = [p for p in Path("/proc").iterdir() if p.name.isdigit() and p.name != me]
    except Exception:
        return True
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
        except Exception:
            continue
        for item in raw.split(b"\x00"):
            if item.startswith(b"WINEPREFIX="):
                val = item[11:].decode("utf-8", "surrogateescape")
                if val and _norm_prefix_path(val) == want:
                    return True
                break
    return False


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


def _user_reg_read(pfx: str, pairs) -> dict:
    """Current values in <pfx>/user.reg for (key, value_name) pairs, as the
    text after '=' ('dword:00000078', '"~ HIGHDPIAWARE"'); None for a value
    that isn't set (or a multi-line one NAGO won't round-trip). Keys are
    returned lower-cased: {(key.lower(), name.lower()): rhs_or_None}."""
    out = {(k.lower(), n.lower()): None for k, n in pairs}
    path = _user_reg_path(pfx) if pfx else None
    if path is None or not path.is_file():
        return out
    try:
        lines = path.read_bytes().decode("utf-8", "surrogateescape").split("\n")
    except Exception:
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


def _dpi_claim(pfx: str, win_exe_path: str = "") -> int:
    """Start a new scaled run in pfx; returns its restore generation. Also
    records what the values looked like before NAGO touched them, so the
    restore puts your own winecfg DPI back instead of deleting it."""
    key = _norm_prefix_path(pfx) if pfx else ""
    pairs = [(k, "LogPixels") for k in _DPI_REG_KEYS]
    if win_exe_path:
        pairs.append((_APPCOMPAT_LAYERS_KEY, win_exe_path))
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
    return gen


def _apply_tool_dpi_direct(pfx: str, dpi: int, win_exe_path: str = "") -> str:
    """Write the Tool UI Scale values straight into user.reg when the prefix
    is idle. Returns 'written' / 'unchanged', or '' when the umu path must be
    used instead (prefix busy, no user.reg yet on a never-run prefix, odd
    exe path)."""
    if not pfx:
        return ""
    edits = [(k, "LogPixels", f"dword:{int(dpi):08x}") for k in _DPI_REG_KEYS]
    if win_exe_path:
        edits.append((_APPCOMPAT_LAYERS_KEY, win_exe_path, '"~ HIGHDPIAWARE"'))
    with _REG_EDIT_LOCK:
        if _prefix_busy(pfx):
            return ""
        return _user_reg_edit(pfx, edits)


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
    edits = [(k, "LogPixels", originals.get((k.lower(), "logpixels")))
             for k in _DPI_REG_KEYS]
    if win_exe_path:
        edits.append((_APPCOMPAT_LAYERS_KEY, win_exe_path,
                      originals.get((_APPCOMPAT_LAYERS_KEY.lower(), win_exe_path.lower()))))
    _what = ("your previous value" if any(e[2] for e in edits) else "Wine's default")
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
                    log(f"tool DPI       restored to {_what} in user.reg ({pfx})")
                    return
                break
        if time.monotonic() > deadline:
            break
        time.sleep(0.5)
    if gen is not None and _DPI_RESTORE_GEN.get(key) != gen:
        return
    if reg_bin:
        _restore_prefix_dpi(reg_bin, env, win_exe_path, originals)
        with _REG_EDIT_LOCK:
            if _DPI_RESTORE_GEN.get(key) == gen or gen is None:
                _DPI_ORIGINALS.pop(key, None)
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
_SVC_KILL_AFTER_S = 4  # still alive this long after SIGTERM → SIGKILL
_SVC_IMAGEPATH_RE = re.compile(r'^"ImagePath"=(?:str\(2\):)?"(.*)"\s*$', re.IGNORECASE)
_svc_imagepath_cache: dict = {}   # system.reg path -> (mtime, frozenset)


def _wine_procs_by_prefix(prefixes) -> dict:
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
        pids = [p for p in Path("/proc").iterdir() if p.name.isdigit()]
    except Exception:
        return out
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
        except Exception:
            continue
        hit = None
        for item in raw.split(b"\x00"):
            if item.startswith(b"WINEPREFIX="):
                val = item[11:].decode("utf-8", "surrogateescape")
                if val:
                    n = _norm_prefix_path(val)
                    if n in want:
                        hit = n
                break
        if hit is None:
            continue
        try:
            argv0 = (pid_dir / "cmdline").read_bytes().split(b"\x00", 1)[0]
            argv0 = argv0.decode("utf-8", "replace")
        except Exception:
            continue
        if len(argv0) < 4 or argv0[1:3] != ":\\":
            continue
        low = argv0.lower()
        if low[3:].startswith("windows\\"):
            continue
        i = low.find(".exe")
        out[hit].append((int(pid_dir.name), low[:i + 4] if i != -1 else low))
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
