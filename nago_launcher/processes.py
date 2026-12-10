"""Steam libraries and running processes: Steam app PIDs, DirectX API detection, killing prefix processes."""

import datetime
import os
import re
import shutil
import signal
import subprocess
import threading
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from .common import _fmt_stamp, XDG_DATA
from .logs import _NAGOLog, _prefix_run_bridge
from .gog import SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL
from .prefix import find_umu_run
from .tools import build_umu_env
from .proton import find_system_wine


_steam_libraries_cache: list | None = None              # None = not scanned yet


def find_steam_libraries() -> list[Path]:
    """
    Return all Steam library root paths on the system.
    Each library contains a steamapps/ folder with appmanifest_*.acf files.
    Result is cached at module level — Steam library locations don't change
    during a session.
    """
    global _steam_libraries_cache
    if _steam_libraries_cache is not None:
        return _steam_libraries_cache

    libraries: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path):
        try:
            resolved = p.resolve()
        except Exception:
            resolved = p
        key = str(resolved)
        if key not in seen and (p / "steamapps").exists():
            seen.add(key)
            libraries.append(p)

    # Standard Steam roots
    candidates = [
        Path.home() / ".steam" / "steam",
        XDG_DATA / "Steam",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
        Path("/usr/share/steam"),
    ]
    for c in candidates:
        _add(c)

    # Read libraryfolders.vdf for any extra library locations
    for root in list(libraries):
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.exists():
            continue
        try:
            text = vdf.read_text(errors="ignore")
            for line in text.splitlines():
                line = line.strip()
                # Format: "path"  "/path/to/library"
                if line.lower().startswith('"path"'):
                    parts = line.split('"')
                    if len(parts) >= 4:
                        extra = Path(parts[3])
                        _add(extra)
        except Exception as e:
            _NAGOLog.session(f"[warn] find_steam_libraries: failed to parse libraryfolders.vdf at {vdf}: {e}")

    _steam_libraries_cache = libraries
    return libraries


def _steam_app_busy(appid: str) -> bool:
    """True while Steam's appmanifest for appid reports anything other than
    'fully installed' (StateFlags 4) — an update, validation or download in
    progress. False when the manifest can't be found or read."""
    try:
        for lib in find_steam_libraries():
            man = lib / "steamapps" / f"appmanifest_{appid}.acf"
            if man.is_file():
                m = re.search(r'"StateFlags"\s+"(\d+)"',
                              man.read_text(encoding="utf-8", errors="ignore"))
                return bool(m) and m.group(1) != "4"
    except Exception:
        pass
    return False


def _steam_running_pid_map() -> "dict[str, set[int]]":
    """get_running_steam_appids with the processes: {appid: {pid, ...}}.
    The poll keeps the pids of a game it has seen and, while any of them is
    alive, checks just those (a stat each) instead of this full /proc pass —
    the reaper process Steam starts the game under lives for the whole
    session, so the set never empties while the game runs."""
    from .stores import _STEAM_TOOL_APPIDS  # late import: stores imports this module
    proc_root = Path("/proc")
    found: dict = {}
    try:
        pids = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except Exception:
        return found
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
            for var in raw.split(b"\x00"):
                if var.startswith(b"SteamAppId="):
                    appid = var[len(b"SteamAppId="):].decode("utf-8", errors="ignore").strip()
                    if appid and appid != "0" and appid not in _STEAM_TOOL_APPIDS:
                        found.setdefault(appid, set()).add(int(pid_dir.name))
                    break  # one SteamAppId per process — stop scanning this environ
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        except Exception:
            continue
    return found


def _any_pid_alive(pids) -> bool:
    return any(os.path.exists(f"/proc/{p}") for p in pids)


# ── Graphics API hint (Edit › Game tab) ───────────────────────────────────────
# Which API a Windows game renders with can't be told from its files (DLLs are
# often loaded by name at runtime, and games load APIs they never draw with —
# DX11 games probing DX12, DX9 games asking ddraw for the VRAM size, DX12
# games playing video through D3D11). The running game can, from two things:
#
#  • Its threads. DXVK ("dxvk-frame", "dxvk-submit", …), vkd3d-proton
#    ("vkd3d_queue", "vkd3d-swapchain-sync") and Wine's own renderer
#    ("wined3d_cs") name their worker threads with SetThreadDescription, and
#    Wine 10 writes those names to /proc/<pid>/task/<tid>/comm
#    (set_native_thread_name). The threads exist only while a device is alive,
#    so a DLL loaded just to probe or query leaves none behind.
#  • Its loaded DLLs. Wine maps every DLL from its file (map_image_into_view →
#    mmap; builtins are linked with 4 KiB file alignment for this), so
#    d3d9.dll, d3d11.dll, … show by name in /proc/<pid>/maps. That says which
#    D3D the DXVK / wined3d threads are serving — they're named the same for
#    every version.
#
# Per process: vkd3d threads → DX12. DXVK or wined3d threads → DX10 / DX11 /
# DX8 (DXVK's d3d8 runs on its d3d9) / DX9 / DirectX 1–7 (ddraw.dll: DirectDraw
# and Direct3D 3–7, which Wine and D7VK implement inside it), first match. No
# D3D threads → OpenGL (opengl32.dll without wined3d.dll, which loads it for
# its GL backend) or Vulkan (vulkan-1.dll without d3d12.dll — vkd3d-proton
# loads vulkan-1, DXVK loads winevulkan). Both loaded → "OpenGL or Vulkan":
# games with both renderers often load both whichever one draws, and neither
# names a thread, so it isn't guessed. Failing those, the loaded-files-only
# legacy rules, which also cover Wine builds older than 10 (no thread names):
# d3d8 → DX8; ddraw → DirectX 1–7 when the process maps no D3D9 or newer.
#
# DirectDraw 2D vs Direct3D 3–7: with Wine's own ddraw they can't be told
# apart from outside — a game reaches Direct3D 3–7 by asking the DirectDraw
# object for it (no DLL of its own), and Wine sets up the same wined3d device
# and thread for 2D. D7VK (the Legacy DirectX switch) can: it loads Wine's
# ddraw beside itself as ddraw_.dll (GE-Proton setup_ddraw, Wineland the
# same), passes 2D calls straight to it, and creates its DXVK device — the
# dxvk-* threads — only when the game makes a Direct3D device. So with D7VK
# loaded: DXVK threads → Direct3D 3–7, none → DirectDraw 2D (D7VK's README:
# no benefit for 2D games). Without it the answer stays "DirectX 1–7" and is
# checked again on a run with the switch on.
_DX_SCAN_RE = re.compile(
    rb"/(ddraw_|ddraw|d3d8|d3d9|d3d10|d3d10_1|d3d10core|d3d11|d3d12|wined3d|"
    rb"opengl32|vulkan-1)\.dll(?: \(deleted\))?$",
    re.MULTILINE)
# Full paths of mapped ddraw.dll files: two different ones (D7VK's and the
# Wine one it proxies to) mean D7VK even if Wine maps the latter by its
# original name. The path is everything from the first "/" (the fields before
# it hold none).
_DX_DDRAW_PATH_RE = re.compile(rb"^[^/\n]*(/[^\n]*/ddraw\.dll)(?: \(deleted\))?$", re.MULTILINE)
_DX_MODERN = frozenset((b"d3d9", b"d3d10", b"d3d10_1", b"d3d10core", b"d3d11", b"d3d12"))
# Thread-name prefixes (comm is cut to 15 bytes) → marker kept beside the DLLs.
_DX_THREADS = ((b"vkd3d", b"@vkd3d"), (b"dxvk-", b"@dxvk"), (b"wined3d_cs", b"@wined3d"))
# (stored key, shown name) in display order.
_DX_APIS = (("dx12", "DirectX 12"), ("dx11", "DirectX 11"), ("dx10", "DirectX 10"),
            ("dx9", "DirectX 9"), ("dx8", "DirectX 8"), ("d3d7", "Direct3D 3–7"),
            ("dd2d", "DirectDraw 2D"), ("dx7", "DirectX 1–7"),
            ("gl", "OpenGL"), ("vk", "Vulkan"), ("glvk", "OpenGL or Vulkan"))
# Answers that say which of 2D / Direct3D a DirectDraw game is.
_DX_DDRAW_SETTLED = frozenset(("d3d7", "dd2d"))
# Seconds after the game is up. Every launch is checked: the first check is
# early so a short session still counts, the later ones catch a game that
# restarts itself on a renderer switch. Each check judges the processes alive
# at that moment and the LAST one that saw a graphics API is the session's
# answer — an early check that caught a launcher bigger than the still-loading
# game is overruled by the next. The answer is appended to the game's list
# (dx_seen) and becomes its "last used" (dx_last).
_DX_SCAN_AT = (30.0, 90.0, 300.0, 600.0)
# Stored in dx_key: bumped when the rules change, so a list the old rules
# built is started over instead of appended to.
_DX_RULES = "r2"

def _proc_tree_pids(root_pid: int, proc_root: str = "/proc") -> set:
    """root_pid, its descendants, and everything still in its session.

    NAGO starts games with start_new_session=True, so the game's whole tree
    shares sid == root_pid — including a child whose launcher parent exited
    (re-parented to init or a subreaper, out of the ppid tree). The ppid walk
    covers the reverse: a wrapper (bwrap, pressure-vessel) that called setsid
    and left the session but is still a descendant."""
    kids: dict = {}
    pids = {root_pid}
    try:
        names = [n for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return pids
    for n in names:
        try:
            with open(f"{proc_root}/{n}/stat", "rb") as f:
                st = f.read()
            # comm may hold spaces and parens — fields resume after the last ')'.
            rest = st[st.rindex(b")") + 2:].split()
            ppid, sid = int(rest[1]), int(rest[3])
        except (OSError, ValueError, IndexError):
            continue
        pid = int(n)
        kids.setdefault(ppid, []).append(pid)
        if sid == root_pid:
            pids.add(pid)
    stack = list(pids)
    while stack:
        for c in kids.get(stack.pop(), ()):
            if c not in pids:
                pids.add(c)
                stack.append(c)
    return pids


def _steam_app_pids(appid: str, proc_root: str = "/proc") -> set:
    """Processes carrying SteamAppId=<appid> — reaper, pressure-vessel, Proton
    and the game under it (the same signal get_running_steam_appids reads)."""
    want = b"SteamAppId=" + str(appid).encode()
    found = set()
    try:
        names = [n for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return found
    for n in names:
        try:
            with open(f"{proc_root}/{n}/environ", "rb") as f:
                env = f.read()
        except OSError:
            continue
        if want in env.split(b"\x00"):
            found.add(int(n))
    return found


def _dx_scan_maps(pids, acc: dict, proc_root: str = "/proc") -> set:
    """Add each process's graphics DLL basenames, and markers for the
    renderer threads it runs (_DX_THREADS), to acc[pid]. Threads are only
    read for processes that map a graphics DLL. Returns those processes —
    the ones alive with a graphics DLL in this check."""
    alive = set()
    for pid in pids:
        try:
            with open(f"{proc_root}/{pid}/maps", "rb") as f:
                data = f.read().lower()
        except OSError:
            continue
        hits = {m.group(1) for m in _DX_SCAN_RE.finditer(data)}
        if not hits:
            continue
        alive.add(pid)
        # Chromium / CEF / Electron helpers (launchers, overlays, store
        # pages) all run with --type=gpu-process / renderer / utility and
        # draw with D3D11 or OpenGL of their own — never the game's API.
        try:
            with open(f"{proc_root}/{pid}/cmdline", "rb") as f:
                cmd = f.read()
            if b"--type=" in cmd:
                hits.add(b"@helper")
            # Program name (Windows or Linux path), to tell the game
            # restarting itself from the launcher it leaves behind.
            acc[("exe", pid)] = re.split(rb"[\\/]", cmd.split(b"\x00", 1)[0])[-1].decode(
                "utf-8", "replace").lower().encode()
        except OSError:
            pass
        # Resident size NOW, to tell the game (gigabytes) from a launcher or
        # wine service that also maps a graphics DLL.
        try:
            with open(f"{proc_root}/{pid}/statm", "rb") as f:
                acc[("rss", pid)] = int(f.read().split()[1])
        except (OSError, ValueError, IndexError):
            pass
        if b"ddraw_" in hits or (b"ddraw" in hits and len(
                set(_DX_DDRAW_PATH_RE.findall(data))) >= 2):
            hits.add(b"@d7vk")
        try:
            tids = os.listdir(f"{proc_root}/{pid}/task")
        except OSError:
            tids = ()
        for tid in tids:
            try:
                with open(f"{proc_root}/{pid}/task/{tid}/comm", "rb") as f:
                    comm = f.read()
            except OSError:
                continue
            for prefix, mark in _DX_THREADS:
                if comm.startswith(prefix):
                    hits.add(mark)
        acc.setdefault(pid, set()).update(hits)
    return alive


def _dx_game_pid(acc: dict, alive=None, exe: bytes = b""):
    """The game's process, of the non-helper processes (limited to `alive`
    when given) that map a graphics DLL. By name first: the one running the
    entry's own exe (`exe`, lowercase basename) — the biggest, if several.
    Otherwise the biggest by resident memory, which also covers Steam (no
    exe in NAGO) and entries whose exe is a launcher that hands off and
    exits. None when nothing has a size."""
    cand = [p for p, d in acc.items() if isinstance(p, int) and b"@helper" not in d
            and (alive is None or p in alive)]
    sizes = {p: acc.get(("rss", p), 0) for p in cand}
    if exe:
        named = [p for p in cand if acc.get(("exe", p)) == exe]
        if named:
            return max(named, key=lambda p: sizes[p])
    if not cand or not any(sizes.values()):
        return None
    return max(cand, key=lambda p: sizes[p])


def _dx_verdict(acc: dict, alive=None, exe: bytes = b"") -> str:
    """Comma list of the APIs seen (stored keys, display order), or ''.

    Read from the game's own process only: helpers (@helper) are skipped and,
    of the rest, the biggest by resident memory is the game. Every process
    in the tree used to count, so a launcher's Chromium pages put
    "DirectX 11 | DirectX 10 | OpenGL" on a Vulkan / DirectX 12 game.
    alive: limit to these processes (the ones the latest check saw), so a
    process that already exited — the old renderer of a game that restarted
    itself — can't decide it. exe: the entry's exe name (_dx_game_pid)."""
    seen = set()
    cand = {p: d for p, d in acc.items() if isinstance(p, int) and b"@helper" not in d
            and (alive is None or p in alive)}
    game = _dx_game_pid(acc, alive, exe)
    if game is not None:
        cand = {game: cand[game]}
    for d in cand.values():
        if b"@vkd3d" in d:
            seen.add("dx12")
        elif b"@d7vk" in d and b"d3d8" not in d:
            # D7VK in this process (its idle D3D9 interface maps d3d9.dll
            # even for 2D, so the generic rules below would say DX9).
            seen.add("d3d7" if b"@dxvk" in d else "dd2d")
        elif b"@dxvk" in d or b"@wined3d" in d:
            # D3D11 first: D3D11 games often map the D3D10 DLLs as well.
            if b"d3d11" in d:
                seen.add("dx11")
            elif b"d3d10" in d or b"d3d10_1" in d or b"d3d10core" in d:
                seen.add("dx10")
            elif b"d3d8" in d:
                seen.add("dx8")
            elif b"d3d9" in d:
                seen.add("dx9")
            elif b"ddraw" in d:
                seen.add("dx7")
        # Vulkan even with d3d12.dll mapped: a game that offers both
        # renderers (RDR2) loads both; DirectX 12 is the vkd3d branch above,
        # decided by vkd3d's threads actually running.
        elif ((b"opengl32" in d and b"wined3d" not in d) or b"vulkan-1" in d):
            _gl = b"opengl32" in d and b"wined3d" not in d
            _vk = b"vulkan-1" in d
            seen.add("glvk" if (_gl and _vk) else "gl" if _gl else "vk")
        elif b"d3d8" in d:
            seen.add("dx8")
        elif b"ddraw" in d and not (d & _DX_MODERN):
            seen.add("dx7")
    if "glvk" in seen and (seen & {"gl", "vk"}):
        seen.discard("glvk")        # another process settled it
    return ",".join(k for k, _n in _DX_APIS if k in seen)


def _kill_steam_appid_processes(appid: str) -> int:
    """Force-kill every process whose environ carries SteamAppId=<appid>.

    Same detection signal as get_running_steam_appids() — reaper,
    pressure-vessel, Proton, and the wine/game processes underneath all
    carry the same SteamAppId, so this catches the whole launch tree in
    one pass. Unlike get_running_steam_appids(), this does NOT filter out
    tool/runtime appids — for a kill we want everything in that tree dead,
    not just the "real" game.

    Steam itself isn't told about this; it will notice the process tree
    died the next time it polls, the same way it already has to recover
    from any ordinary crash. Returns the number of processes killed."""
    proc_root = Path("/proc")
    killed = 0
    try:
        pids = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except Exception:
        return killed
    target = f"SteamAppId={appid}".encode()
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
            if target in raw.split(b"\x00"):
                os.kill(int(pid_dir.name), signal.SIGKILL)
                killed += 1
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        except Exception:
            continue
    return killed


def _kill_wineprefix_processes(pfx: str) -> int:
    """Force-kill every process whose environ carries WINEPREFIX=<pfx>.

    Hard backstop for _kill_wineserver_for_prefix() — wineserver -k asks its
    clients to terminate via its own internal protocol, which real-world
    reports describe as "fairly clean" but not guaranteed (stragglers like
    winedevice.exe are a documented case that survives it and only responds
    to a direct SIGKILL). Same /proc-scan-and-SIGKILL pattern already used
    for Steam — don't trust wineserver's cooperation, verify and finish the
    job directly. Returns the number of processes killed."""
    if not pfx:
        return 0
    proc_root = Path("/proc")
    killed = 0
    try:
        pids = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except Exception:
        return killed
    target = f"WINEPREFIX={pfx}".encode()
    for pid_dir in pids:
        try:
            raw = (pid_dir / "environ").read_bytes()
            if target in raw.split(b"\x00"):
                os.kill(int(pid_dir.name), signal.SIGKILL)
                killed += 1
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        except Exception:
            continue
    return killed


def _count_wineprefix_processes(pfx: str) -> int:
    """Count (don't kill) processes whose environ carries WINEPREFIX=<pfx>.

    Detection-only twin of _kill_wineprefix_processes(), used to decide whether
    to show the "Kill Prefix Processes" context-menu item — the item only
    appears when there's actually something stuck, so its presence is itself
    the diagnostic. Runs on the UI thread during menu build, so it must stay
    cheap: measured ~0.7ms for 55 processes, so ~5ms on a busy desktop, which
    is inside a frame budget. Never raises; returns 0 on any error so a failed
    scan simply hides the item rather than breaking the menu."""
    if not pfx:
        return 0
    target = f"WINEPREFIX={pfx}".encode()
    found = 0
    try:
        pids = [p for p in Path("/proc").iterdir() if p.name.isdigit()]
    except Exception:
        return 0
    for pid_dir in pids:
        try:
            if target in (pid_dir / "environ").read_bytes().split(b"\x00"):
                found += 1
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        except Exception:
            continue
    return found


def _kill_wineserver_for_prefix(pfx: str, log_fn=None):
    """Shut down wineserver for a specific WINEPREFIX, then directly SIGKILL
    anything left over.

    wineserver -k asks its clients to terminate via its own internal
    protocol — that's a polite request, not a guarantee. So this always
    follows up with _kill_wineprefix_processes(), a direct /proc scan and
    SIGKILL of anything still tagged to this prefix, regardless of whether
    wineserver -k succeeded, timed out, or wineserver wasn't even installed.
    That follow-up sweep is the actual guarantee; wineserver -k is just the
    first, gentler attempt that lets well-behaved clients clean up first.

    log_fn: optional callable(str) for the backstop sweep's kill count.
    Takes a callback rather than calling _NAGOLog directly because this
    function is shared between two different log buffers depending on
    caller — the main game's Force Terminate logs to the launch buffer,
    Run-in-Prefix's Stop button logs to the prefix-run buffer — and this
    function has no way to know which context it's running in."""
    if pfx:
        wineserver_bin = shutil.which("wineserver")
        if wineserver_bin:
            try:
                subprocess.run(
                    [wineserver_bin, "-k"],
                    env={**os.environ, "WINEPREFIX": pfx},
                    timeout=5,
                )
            except Exception:
                pass
    _killed = _kill_wineprefix_processes(pfx)
    if log_fn:
        log_fn(f"wineserver backstop sweep  killed={_killed} straggler process(es)")


def _kill_wineserver_for_prefix_async(pfx: str, log_fn=None):
    """Fire-and-forget version of _kill_wineserver_for_prefix() for UI-thread
    call sites. The synchronous version's subprocess.run() has a 5-second
    timeout — fine from a background worker, but called directly from a Qt
    slot (no QThread involved) it would freeze the whole UI for up to 5
    seconds if wineserver is slow to respond. Runs on a daemon thread instead
    so Force Terminate / Run-in-Prefix Stop never block the window."""
    threading.Thread(target=_kill_wineserver_for_prefix, args=(pfx, log_fn), daemon=True).start()


def _prefix_run_log_header(game_name: str, exe_path: str, pfx: str,
                            proton_arg: str, umu_bin: str, raw_env: str = "",
                            share_paths: str = "") -> None:
    """Write a start banner to the shared Run-in-Prefix log. That log is one
    buffer (_NAGOLog._proton_lines) fed by _prefix_run_bridge — both the
    dialog's embedded 'Run in Prefix' tab and the global Logs page tab
    watch the same stream, so a run triggered from either GameDialog's
    button or the game card's right-click menu shows up in both places
    live. Multiple runs across different games can interleave in that
    stream, so every run is bracketed with a named banner to keep it
    readable."""
    ts = _fmt_stamp(datetime.datetime.now())
    lines = [
        "=" * 64,
        f"RUN IN PREFIX — {game_name}",
        f"  started : {ts}",
        f"  exe     : {exe_path}",
        f"  prefix  : {pfx}",
        f"  proton  : {proton_arg}",
        f"  runner  : {umu_bin}",
    ]
    if raw_env:
        lines.append(f"  env vars: {raw_env}")
    if share_paths:
        lines.append(f"  share   : {share_paths}  (outside $HOME, exposed to sandbox)")
    lines.append("=" * 64)
    for line in lines:
        _NAGOLog.prefix_run(line)
        _prefix_run_bridge.line_ready.emit(line)


def _prefix_run_exit_status(returncode) -> str:
    """Footer text for a run that ended on its own. A non-zero code is
    reported, not treated as a failure: installers exit non-zero for
    ordinary reasons (3010 = reboot wanted, 1602 = user cancelled), so this
    stays a log line and a status message — no pop-up. It used to say
    'finished ok' unconditionally, even when umu died before starting."""
    if returncode in (0, None):
        return "finished ok"
    return f"exited with code {returncode}"


def _resolve_prefix_run_runner(proton_value: str) -> dict:
    """Pick what Run in Prefix executes with, for both entry points (the Edit
    dialog button and the card's right-click item) so they can't drift apart.

    Returns {"bin", "proton_arg", "native_wine", "error_title", "error"}.
    A non-empty "error" means abort and show it.

    System Wine (SYSTEM_WINE_SENTINEL) runs through the distro `wine`
    directly — same fork as the launch path and _get_prefix_tool_env. It
    used to fall through to umu, which received the sentinel string as
    PROTONPATH and died with "toolmanifest.vdf not found"."""
    val = (proton_value or "").strip()
    if val == SYSTEM_WINE_SENTINEL:
        sw = find_system_wine()
        if not sw:
            return {"bin": "", "proton_arg": "", "native_wine": True,
                    "error_title": "System Wine Not Found",
                    "error": ("This entry is set to System Wine, but no 'wine' "
                              "binary was found on PATH.\n\nInstall Wine via "
                              "your package manager, or pick a Proton build.")}
        return {"bin": sw["wine"], "proton_arg": "system wine",
                "native_wine": True, "error_title": "", "error": ""}
    umu_bin = find_umu_run()
    if not umu_bin:
        return {"bin": "", "proton_arg": "", "native_wine": False,
                "error_title": "umu-launcher Not Found",
                "error": ("umu-launcher is required to run executables in a "
                          "Proton prefix.\n\nInstall it from Settings → "
                          "Tools.")}
    # umu's PROTONPATH wants a directory, not the 'proton' script. Auto
    # options pass straight through; build_umu_env interprets them.
    proton_arg = ""
    if val in (UMU_DEFAULT_SENTINEL, "GE-Proton"):
        proton_arg = val
    elif val:
        p = Path(val).resolve()
        if p.is_file() and p.name == "proton":
            proton_arg = str(p.parent)
        elif p.is_dir():
            proton_arg = str(p)
        else:
            proton_arg = val
    if not proton_arg:
        proton_arg = "GE-Proton"
    return {"bin": umu_bin, "proton_arg": proton_arg, "native_wine": False,
            "error_title": "", "error": ""}


def _nago_entries_running_in_prefix(pfx: str) -> list:
    """Names of NAGO games/Utilities currently running in this prefix (both
    grids). UI thread only — it reads the main window's pages. Empty when
    nothing runs there, the window can't be found, or on any error."""
    if not pfx:
        return []
    try:
        for w in QApplication.topLevelWidgets():
            page = getattr(w, "library_page", None)
            if page is not None and hasattr(page, "_prefix_peers_running"):
                return list(page._prefix_peers_running(pfx, -1))
    except Exception:
        pass
    return []


def _prefix_run_env(runner: dict, pfx: str, exe_path: str, also_share=()) -> dict:
    """Base environment for a Run in Prefix, before the user's filtered env
    vars. System Wine gets WINEPREFIX only — the same top-level prefix the
    launch path hands it — and none of umu's Steam-runtime variables.

    also_share: the game's own exe / install folder. umu's sandbox only sees
    $HOME plus the drives listed in STEAM_COMPAT_LIBRARY_PATHS; sharing just
    the picked file's drive left a game on /mnt/… invisible, so an expansion
    installer read the right path from the registry, found nothing there and
    said "game installation not found" (Honey Select 2's DX expansion)."""
    if runner["native_wine"]:
        env = os.environ.copy()
        env["WINEPREFIX"] = pfx
        return env
    return build_umu_env(
        os.environ.copy(),
        wineprefix=pfx,
        proton_path=runner["proton_arg"],
        game_id="",   # empty → build_umu_env omits GAMEID → umu defaults to umu-default (same convention as game launches)
        store="",
        extra_share_paths=[exe_path, *[p for p in also_share if p]],
        disable_protonfixes=True,  # arbitrary exe, no fixes wanted — see build_umu_env
    )


def _prefix_run_log_footer(game_name: str, status: str) -> None:
    """Write the matching end banner for _prefix_run_log_header(). status is
    a short human string: 'finished ok', 'failed: <err>', or
    'force-terminated'."""
    ts = _fmt_stamp(datetime.datetime.now())
    lines = [
        "-" * 64,
        f"END OF RUN — {game_name}  ({status})",
        f"  finished: {ts}",
        "-" * 64,
        "",
    ]
    for line in lines:
        _NAGOLog.prefix_run(line)
        _prefix_run_bridge.line_ready.emit(line)
