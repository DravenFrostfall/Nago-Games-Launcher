"""Steam Launch Options wrapper. Pass Steam's expanded command through unchanged."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing


def _matches_app(appid):
    ids = {os.environ[k] for k in ("SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID")
           if os.environ.get(k)}
    return ids == {appid}


def _target(command, appid):
    """Trust the executable argument of Proton, never an arbitrary .exe in game args."""
    from nago_launcher.programs import is_helper

    if not appid.isascii() or not appid.isdecimal() or not _matches_app(appid):
        return None
    candidates = [command[i + 2] for i, arg in enumerate(command[:-2])
                  if Path(arg).name == "proton" and command[i + 1] in ("waitforexitandrun", "run")]
    if len(candidates) != 1:
        return None
    exe = Path(candidates[0])
    if not exe.is_absolute():
        exe = Path.cwd() / exe
    exe = exe.resolve(strict=True)
    name = exe.name.lower()
    if (not exe.is_file() or exe.suffix.lower() != ".exe" or is_helper(str(exe))
            or name in {"playrdr2.exe", "playgtav.exe", "playgtaiv.exe", "start.exe",
                        "launch.exe", "play.exe", "bootstrap.exe", "patcher.exe"}
            or any(t in name for t in ("launcher", "anticheat", "start_protected_game",
                                       "crashreport", "unins", "setup", "redist"))):
        return None
    root = next((p for p in exe.parents if p.parent.name == "common"
                 and p.parent.parent.name == "steamapps"), None)
    if not root:
        return None
    library = root.parent.parent
    manifest = library / f"appmanifest_{appid}.acf"
    match = re.search(r'(?im)^\s*"installdir"\s+"([^"]+)"', manifest.read_text(errors="replace"))
    if not match or match[1] != root.name:
        return None
    if os.getenv("STEAM_COMPAT_INSTALL_PATH") and Path(os.environ["STEAM_COMPAT_INSTALL_PATH"]).resolve() != root:
        return None
    # Unreal's small root bootstrapper hands off to the shipping binary.
    # Do not choose arbitrarily between several possible renderers.
    if exe.parent == root and (root / "Engine").is_dir():
        shipping = [p for p in root.glob("*/Binaries/Win64/*") if p.is_file()
                    and p.name.lower().endswith("-shipping.exe") and p.relative_to(root).parts[0] != "Engine"]
        if len(shipping) != 1 or shipping[0].resolve() != shipping[0]:
            return None
        exe = shipping[0]
    prefix = os.getenv("STEAM_COMPAT_DATA_PATH") or str(library / "compatdata" / appid)
    return exe, prefix


def _log(appid, message):
    """Bounded per-app diagnostics. Never record the command or environment."""
    print(f"NAGO Steam: {message}", file=sys.stderr)
    if not appid.isascii() or not appid.isdigit():
        return
    try:
        from nago_launcher.common import NAGO_HOME
        path = NAGO_HOME / "logs" / f"steam-optiscaler-{appid}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 65536:
            path.replace(path.with_suffix(".old"))
        with path.open("a", encoding="utf-8") as file:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=file)
    except (ImportError, OSError):
        pass


def _prepare(gid, appid, command):
    from nago_launcher.common import DB_PATH
    from nago_launcher import optiscaler as opti, reshade

    if not (gid.isascii() and gid.isdecimal() and appid.isascii() and appid.isdecimal()):
        return None
    if not _matches_app(appid):
        _log(appid, "Skipped: Steam App ID mismatch")
        return None
    # Process interrupted runs before all mode checks, including old lines
    # still pasted in Steam when the user has since selected Off.
    prior = opti._load_state().get(gid)
    if prior and prior.get("steam_pid") and prior.get("appid", appid) == appid:
        if opti._steam_active(prior) or opti.steam_activity(prior.get("pfx", "")) != "idle":
            _log(appid, "Existing session active, leaving its deployment alone")
            return None
        opti._undeploy(gid, generation=prior["gen"])
        if gid in opti._load_state():
            _log(appid, "Cleanup pending, verify that the original drive is available")
            return None
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("SELECT steam_opts, dx_seen, dx_last, dx_key FROM games WHERE game_type='steam' "
                          "AND exe_path=? AND is_tool=0 AND "
                          "CASE WHEN steam_opti_id>0 THEN steam_opti_id ELSE id END = CAST(? AS INTEGER)",
                          (appid, gid)).fetchall()
    if len(rows) != 1:
        _log(appid, "Skipped: no unique matching library entry")
        return None
    options = json.loads(rows[0][0] or "{}")
    setting = options.get("opti_nago")
    if setting and (options.get("opti_dll") or opti.parse_opti_setting(setting)["proton"]):
        setting = ""
    shade = options.get("reshade")
    if not setting and not shade:
        _log(appid, "NAGO mode disabled")
        return None
    if setting and os.getenv("PROTON_USE_OPTISCALER", "").strip().lower() not in ("", "0", "false", "no", "off"):
        _log(appid, "Skipped: Proton OptiScaler enabled")
        setting = ""
        if not shade:
            return None
    target = _target(command, appid)
    if not target:
        _log(appid, "Skipped: launcher, native game or unverified executable")
        return None
    exe, prefix = target
    game = dict(id=gid, game_type="steam", exe_path=str(exe), _steam_target=exe.parent,
                _steam_appid=appid, dx_seen=rows[0][1], dx_last=rows[0][2], dx_key=rows[0][3])
    result = opti.optiscaler_deploy(game, setting, prefix) if setting else None
    if result:
        result.update(opti=True, env={})
    if shade:
        # OptiScaler is in already: a ReShade problem must not take it back out.
        try:
            extra = reshade.reshade_deploy(game, shade, prefix, result and result["gen"],
                                           proton_opti=opti.proton_optiscaler_name(os.environ))
        except Exception as exc:
            _log(appid, f"ReShade unavailable ({type(exc).__name__}: {exc})")
            extra = None
        if extra and result:
            result["overrides"] += extra["overrides"]
            result["env"] = extra["env"]
        else:
            result = result or extra
    for line in opti._NAGOLog._launch_lines:
        _log(appid, line)
    if not result:
        _log(appid, "Skipped: existing files, missing tools or active deployment")
    return result


def run(gid, appid, command):
    from nago_launcher.steam_options import without_loaders, with_loader
    # Remove only the generated preview before a possible pass-through.
    # ASI Auto may pick a different loader when the real executable is known.
    if command and command[0].startswith("--nago-dll="):
        name = command[0].partition("=")[2]
        command = command[1:]
        raw = without_loaders(os.getenv("WINEDLLOVERRIDES", ""), name)
        if raw:
            os.environ["WINEDLLOVERRIDES"] = raw
        else:
            os.environ.pop("WINEDLLOVERRIDES", None)
    try:
        result = _prepare(gid, appid, command)
    except Exception as exc:
        _log(appid, f"OptiScaler and ReShade unavailable ({type(exc).__name__}: {exc})")
        result = None
    if not result:
        os.execvpe(command[0], command, os.environ)

    from nago_launcher import optiscaler as opti
    try:
        env = os.environ.copy()
        if result.get("opti"):
            env.pop("PROTON_USE_OPTISCALER", None)
        for name, value in result["env"].items():
            env.setdefault(name, value)
        from nago_launcher.prefix import builtin_overrides
        for name in builtin_overrides(env.get("WINEDLLOVERRIDES", ""), result["overrides"]):
            _log(appid, f"{name}.dll won't load: WINEDLLOVERRIDES keeps Wine's own")
        for name in result["overrides"]:
            env["WINEDLLOVERRIDES"], _ = with_loader(env.get("WINEDLLOVERRIDES", ""), name)
        paths = env.get("STEAM_COMPAT_LIBRARY_PATHS", "").split(":")
        paths += [str(p) for p in (opti.OPTISCALER_HOME, opti.RESHADE_HOME) if str(p) not in paths]
        env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(filter(None, paths))
        return subprocess.call(command, env=env)
    finally:
        try:
            if opti.steam_cleanup(gid, result["gen"], owner=True):
                _log(appid, "Cleanup complete")
            else:
                _log(appid, "Waiting for game handoff or cleanup retry")
                subprocess.Popen([sys.executable, "-E", str(Path(__file__).resolve()),
                                  "--cleanup", gid, appid, str(result["gen"])],
                                 start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            _log(appid, f"Cleanup deferred ({exc})")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    if sys.argv[1] == "--cleanup":
        from nago_launcher import optiscaler
        done = optiscaler.steam_cleanup(sys.argv[2], int(sys.argv[4]), background=True)
        _log(sys.argv[3], "Cleanup complete" if done else "Cleanup deferred until next run")
    else:
        sys.exit(run(sys.argv[1], sys.argv[2], sys.argv[3:]))
