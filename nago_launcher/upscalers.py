"""Detecting in-game upscalers (FSR, DLSS, XeSS) and OptiScaler in game folders."""

import json
import os
import re
import struct
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QObject

from .logs import _NAGOLog
from .db import db_con
from .saves import _game_scan_root


# ── OptiScaler injection names ───────────────────────────────────────────────
# Proton-CachyOS and GE-Proton 11+ install OptiScaler INTO THE PREFIX at
# drive_c/windows/system32/umu/ (hardcoded in protonfixes/upscalers.py — every
# manifest entry there is a string literal under that path, there is no
# game-directory branch anywhere in that module). The package ships one symlink
# per supported hijack name, all pointing at OptiScaler.dll; which one is used
# at launch is picked by PROTON_OPTISCALER_NAME.
#
# protonfixes passes that value straight through to WINE_OPTISCALER_NAME with
# NO validation (upscalers.py:661, `env.get('PROTON_OPTISCALER_NAME', 'dxgi.dll')`)
# — so naming a link the installed package doesn't have fails silently: no error,
# no log line, OptiScaler simply never loads. Hence _optiscaler_names_in_prefix().
#
# Verified on disk 02-09-2026 across three prefixes: the union is exactly these
# four; older packages shipped only the first three (a prefix last written in
# June had no winmm link). The set is package-version dependent, so this list is
# only the fallback for "no prefix to look at yet".
OPTISCALER_DLL_NAMES = ["dxgi.dll", "d3d12.dll", "dbghelp.dll", "winmm.dll"]
OPTISCALER_PREFIX_SUBDIR = ("drive_c", "windows", "system32", "umu")


def _optiscaler_dir(prefix_base: str) -> "Path | None":
    """The OptiScaler/upscaler staging dir inside a prefix, or None if absent.

    Pure lookup — never creates anything. prefix_base is the prefix folder
    itself (no 'pfx' segment); see _current_prefix_base().
    """
    if not prefix_base:
        return None
    try:
        d = Path(prefix_base).joinpath(*OPTISCALER_PREFIX_SUBDIR)
        return d if d.is_dir() else None
    except Exception:
        return None


def _optiscaler_names_in_prefix(prefix_base: str) -> set:
    """Hijack names actually installed in this prefix, as a set of filenames.

    An EMPTY set means "unknown" — either the prefix has no staging dir, or
    OptiScaler.dll isn't there (the dir also holds plain FSR4/DLSS/XeSS DLLs,
    which protonfixes stages unconditionally, so its mere existence proves
    nothing about OptiScaler). Callers must treat empty as "no information",
    never as "no names supported".
    """
    d = _optiscaler_dir(prefix_base)
    if d is None:
        return set()
    try:
        if not (d / "OptiScaler.dll").exists():
            return set()
        # Symlinks only: the real OptiScaler.dll and the staged upscaler DLLs
        # are regular files and are not injection targets.
        return {e.name for e in d.iterdir() if e.is_symlink()}
    except Exception:
        return set()


def _pe_file_version(path) -> "tuple | None":
    """Version stamped inside a Windows DLL (what Properties -> Details shows),
    as an int tuple like (310, 9, 1, 0). Reads only the PE header and the
    resource section (a few kB) — upscaler DLLs like libxess.dll are 50+ MB
    and keep their version info at the end. VS_FIXEDFILEINFO first, then the
    ProductVersion string ('310,9,1,0' / '4.1.1.0'). None when unreadable."""
    try:
        with open(path, "rb") as f:
            h = f.read(65536)
            if h[:2] != b"MZ":
                return None
            pe = struct.unpack_from("<I", h, 0x3C)[0]
            if pe + 24 > len(h) or h[pe:pe + 4] != b"PE\x00\x00":
                return None
            nsec = struct.unpack_from("<H", h, pe + 6)[0]
            sec = pe + 24 + struct.unpack_from("<H", h, pe + 20)[0]
            data = None
            for i in range(nsec):
                o = sec + 40 * i
                if o + 40 > len(h):
                    break
                if h[o:o + 8].rstrip(b"\x00") == b".rsrc":
                    rawsize, rawptr = struct.unpack_from("<II", h, o + 16)
                    f.seek(rawptr)
                    data = f.read(min(rawsize, 8 * 1024 * 1024))
                    break
    except (OSError, struct.error):
        return None
    if not data:
        return None
    i = data.find(b"\xbd\x04\xef\xfe")              # VS_FIXEDFILEINFO signature
    if i >= 0 and i + 16 <= len(data):
        ms, ls = struct.unpack_from("<II", data, i + 8)
        v = (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
        if any(v):
            return v
    key = "ProductVersion".encode("utf-16-le") + b"\x00\x00"
    j = data.find(key)
    if j >= 0:
        j += len(key)
        j += (-j) % 4
        end = j
        while end + 1 < len(data) and data[end:end + 2] != b"\x00\x00":
            end += 2
        try:
            txt = data[j:end].decode("utf-16-le")
        except UnicodeDecodeError:
            txt = ""
        nums = [int(n) for n in re.findall(r"\d+", txt)[:4]]
        if nums:
            return tuple(nums + [0] * (4 - len(nums)))
    return None


def _detect_upscaler_dlls(exe_path: str, install_dir: str = "",
                          paths_out: "list | None" = None) -> list:
    """
    Upscalers a game ships, read from its own DLLs — names AND the version
    stamped inside each one (_pe_file_version), so nothing is inferred from
    file names alone.

    Root: install_dir when it's a real directory (from the DB), else
    _game_scan_root(exe). One depth-bounded os.walk (<= 12) collects matching
    files; only those few DLLs are then opened, and only their resource
    section is read.

    Returns [(text, tone)], tone in "good" (FSR 4, or FSR 3.1 DX12 that
    Proton's FSR4 upgrade can swap), "plain", "warn" (OptiScaler installed).

    Verified against real installs (09-11): the FSR SDK 2.x upscaler DLL's
    version IS the FSR version (KCD II 4.0.2, Witcher 3 4.1.1); DLSS 310.x
    is the DLSS 4 generation; libxess.dll carries the XeSS version.
    PROTON_FSR4_UPGRADE drops amdxcffx64.dll (AMD's D3D12 extension) into
    the prefix, so only the DX12 FSR 3.1 DLL is marked as upgradable.
    OptiScaler files in the game folder mean the game's own upscaler DLLs may
    have been replaced (Grounded 2: amd_fidelityfx_dx12.dll stamped 2.2.0
    next to OptiScaler.ini), so a non-1.x FSR 3.1 DLL is not trusted then.

    Not detectable: FSR 1/2/3.0 compiled into the exe (no DLL to find).

    paths_out, when given, receives every matched file path (used for the
    saved fingerprint in _upscaler_scan_cached).
    """
    if install_dir and Path(install_dir).is_dir():
        root = Path(install_dir)
    else:
        root = _game_scan_root(exe_path)
    if root is None or not root.is_dir():
        return []

    _WANT = {
        "amd_fidelityfx_upscaler.dll", "amd_fidelityfx_upscaler_dx12.dll",
        "amd_fidelityfx_framegeneration.dll", "amd_fidelityfx_framegeneration_dx12.dll",
        "amd_fidelityfx_dx12.dll", "amd_fidelityfx_vk.dll",
        "ffx_fsr3upscaler_x64.dll", "ffx_fsr3_x64.dll", "ffx_frameinterpolation_x64.dll",
        "ffx_fsr2_api_x64.dll", "ffx_fsr2_api_dx12_x64.dll", "ffx_fsr2_api_vk_x64.dll",
        "amd_fsr2_api_x64.dll",
        "nvngx_dlss.dll", "nvngx_dlssg.dll", "nvngx_dlssd.dll",
        "libxess.dll", "libxess_fg.dll", "igxess.dll", "xefx.dll", "xefx_loader.dll",
        # OptiScaler tell-tales (mod, not native support)
        "optiscaler.ini", "optiscaler.dll", "optiscaler.log", "amdxcffx64.dll",
    }
    found: dict = {}   # lowercase name -> [paths]
    # 12, not 6: Unreal plugins nest deep. Windrose keeps DLSS 9 levels down
    # (R5/Plugins/3rdParty/DLSS/Plugins/DLSS/Binaries/ThirdParty/Win64) and
    # its FSR DLLs 10 down (.../FSR/FSR/Source/fidelityfx-sdk/Kits/FidelityFX/
    # signedbin); Satisfactory's FSR is 8 down. Runs once per game update.
    _MAX_DEPTH = 12
    root_str = os.path.normpath(str(root))
    base_depth = root_str.count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root_str):
        if dirpath.count(os.sep) - base_depth >= _MAX_DEPTH:
            dirnames[:] = []
        for _fn in filenames:
            nl = _fn.lower()
            if nl in _WANT:
                found.setdefault(nl, []).append(os.path.join(dirpath, _fn))

    def _ver(*names):
        """Highest version among all copies of the named DLLs, or None."""
        best = None
        for n in names:
            for pth in found.get(n, ()):
                v = _pe_file_version(pth)
                if v and (best is None or v > best):
                    best = v
        return best

    def _v3(v):
        return f"{v[0]}.{v[1]}.{v[2]}"

    has = lambda *ns: any(n in found for n in ns)
    opti = has("optiscaler.ini", "optiscaler.dll", "optiscaler.log", "amdxcffx64.dll")
    out: list = []

    # ── FSR ──
    if has("amd_fidelityfx_upscaler.dll", "amd_fidelityfx_upscaler_dx12.dll"):
        v = _ver("amd_fidelityfx_upscaler.dll", "amd_fidelityfx_upscaler_dx12.dll")
        t = f"FSR {_v3(v)}" if v else "FSR 4"
        if has("amd_fidelityfx_framegeneration.dll", "amd_fidelityfx_framegeneration_dx12.dll"):
            t += " + FG"
        out.append((t, "good"))
    else:
        dx12 = has("amd_fidelityfx_dx12.dll")
        if dx12 and opti:
            v = _ver("amd_fidelityfx_dx12.dll")
            dx12 = bool(v) and v[0] == 1        # 1.x = the game's own FSR 3.1
        vk = has("amd_fidelityfx_vk.dll")
        if dx12 and vk:
            out.append(("FSR 3.1 · FSR 4 upgrade on DX12", "good"))
        elif dx12:
            out.append(("FSR 3.1 · FSR 4 upgrade", "good"))
        elif vk:
            out.append(("FSR 3.1 (Vulkan)", "plain"))
        elif has("ffx_fsr3upscaler_x64.dll", "ffx_fsr3_x64.dll", "ffx_frameinterpolation_x64.dll"):
            out.append(("FSR 3.0", "plain"))
        elif has("ffx_fsr2_api_x64.dll", "ffx_fsr2_api_dx12_x64.dll",
                 "ffx_fsr2_api_vk_x64.dll", "amd_fsr2_api_x64.dll"):
            out.append(("FSR 2", "plain"))

    # ── DLSS ── (310.x = DLSS 4 generation)
    if has("nvngx_dlss.dll", "nvngx_dlssg.dll", "nvngx_dlssd.dll"):
        v = _ver("nvngx_dlss.dll") or _ver("nvngx_dlssg.dll", "nvngx_dlssd.dll")
        if v:
            gen = 4 if v[0] >= 310 else v[0]
            t = f"DLSS {gen} ({_v3(v)})"
        else:
            t = "DLSS"
        if has("nvngx_dlssg.dll"):
            t += " + FG"
        if has("nvngx_dlssd.dll"):
            t += " + RR"
        out.append((t, "plain"))

    # ── XeSS ──
    if has("libxess.dll"):
        v = _ver("libxess.dll")
        t = f"XeSS {_v3(v)}" if v else "XeSS"
        if has("libxess_fg.dll"):
            t += " + FG"
        out.append((t, "plain"))
    elif has("igxess.dll", "xefx.dll", "xefx_loader.dll"):
        out.append(("XeSS (pre-1.0)", "plain"))

    if opti:
        out.append(("OptiScaler installed", "warn"))

    if paths_out is not None:
        for _ps in found.values():
            paths_out.extend(_ps)
    return out


def _upscaler_scan_cached(game_id, exe_path: str, install_dir: str = "",
                          extra_watch: "list | None" = None) -> list:
    """_detect_upscaler_dlls with the result saved in the game's
    upscaler_scan column, so the game folder is only walked again when
    something changed. The fingerprint is the mtime of: the exe, the exe's
    folder (mods dropped next to it, e.g. OptiScaler), the install folder,
    and every upscaler file found plus its folder (a patch or DLSS swapper
    replacing nvngx_dlss.dll in place). A handful of stat() calls per check.
    Known blind spot: a new upscaler DLL added in a folder that had none and
    isn't the exe's folder, without the exe changing.

    Steam entries have no exe (exe_path holds the app ID): pass "" and the
    game's appmanifest_<appid>.acf in extra_watch — Steam rewrites it on
    every update, which makes it the update signal."""
    def _mt(pth):
        try:
            return os.stat(pth).st_mtime_ns
        except OSError:
            return -1

    root = install_dir if install_dir and Path(install_dir).is_dir() else ""
    try:
        con = db_con()
        row = con.execute("SELECT upscaler_scan FROM games WHERE id=?",
                          (game_id,)).fetchone()
        con.close()
        saved = json.loads(row[0]) if row and row[0] else None
    except Exception:
        saved = None
    # v2: scan depth 6 -> 12; v1 results may have missed deep Unreal plugins.
    if (isinstance(saved, dict) and saved.get("v") == 2
            and saved.get("exe") == exe_path and saved.get("root") == root
            and all(_mt(pth) == mt for pth, mt in saved.get("sig", []))):
        return [tuple(x) for x in saved.get("res", [])]

    found: list = []
    res = _detect_upscaler_dlls(exe_path, install_dir=install_dir, paths_out=found)
    watch = [exe_path, os.path.dirname(exe_path)] if exe_path else []
    if root:
        watch.append(root)
    watch += list(extra_watch or [])
    for pth in found:
        watch += [pth, os.path.dirname(pth)]
    sig = [[pth, _mt(pth)] for pth in dict.fromkeys(watch)]
    try:
        con = db_con()
        con.execute("UPDATE games SET upscaler_scan=? WHERE id=?",
                    (json.dumps({"v": 2, "exe": exe_path, "root": root,
                                 "sig": sig, "res": res}), game_id))
        con.commit()
        con.close()
    except Exception as e:
        _NAGOLog.session(f"[upscaler] could not save scan for game {game_id}: {e}")
    return res


class _UpscalerScanBridge(QObject):
    """Delivers a background upscaler scan result to the dialog's thread."""
    done = pyqtSignal(object, object)   # (token, [(text, tone)])
