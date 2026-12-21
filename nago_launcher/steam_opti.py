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


def _target(command, appid):
    """Trust the executable argument of Proton, never an arbitrary .exe in game args."""
    from nago_launcher.programs import is_helper

    if not appid.isascii() or not appid.isdecimal():
        return None
    ids = {os.environ[k] for k in ("SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID")
           if os.environ.get(k)}
    if ids != {appid}:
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


def _prepare(gid, appid, command):
    from nago_launcher.common import DB_PATH
    from nago_launcher import optiscaler as opti

    if not gid.isascii() or not gid.isdecimal():
        return None
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute("SELECT steam_opts FROM games WHERE id=? AND game_type='steam' "
                         "AND exe_path=? AND is_tool=0", (gid, appid)).fetchone()
    if not row:
        return None
    options = json.loads(row[0] or "{}")
    setting = options.get("opti_nago")
    if not setting or options.get("opti_dll") or opti.parse_opti_setting(setting)["proton"]:
        return None
    if os.environ.get("PROTON_USE_OPTISCALER"):
        print("NAGO: skipping deployment because Proton OptiScaler is already enabled.", file=sys.stderr)
        return None
    target = _target(command, appid)
    if not target:
        return None
    exe, prefix = target
    game = dict(id=gid, game_type="steam", exe_path=str(exe), _steam_target=exe.parent)
    result = opti.optiscaler_deploy(game, setting, prefix)
    if result:
        return result, prefix
    return None


def run(gid, appid, command):
    # A missing NAGO profile, unavailable dependencies or a moved game must
    # never prevent Steam from starting the original command.
    try:
        prepared = _prepare(gid, appid, command)
    except Exception as exc:
        print(f"NAGO: OptiScaler unavailable ({exc})", file=sys.stderr)
        prepared = None
    if not prepared:
        print("NAGO: starting Steam command without managed OptiScaler.", file=sys.stderr)
        os.execvpe(command[0], command, os.environ)

    from nago_launcher import optiscaler as opti
    from nago_launcher.prefix import parse_dll_overrides
    result, prefix = prepared
    try:
        env = os.environ.copy()
        raw = env.get("WINEDLLOVERRIDES", "")
        covered, _ = parse_dll_overrides(raw)
        extra = [name for name in result["overrides"] if name.lower() not in covered]
        if extra:
            env["WINEDLLOVERRIDES"] = ";".join(filter(None, (raw, ",".join(extra) + "=n,b")))
        # Make the symlink destinations visible to pressure-vessel.
        paths = env.get("STEAM_COMPAT_LIBRARY_PATHS", "").split(":")
        if str(opti.OPTISCALER_HOME) not in paths:
            env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(filter(None, paths + [str(opti.OPTISCALER_HOME)]))
        return subprocess.call(command, env=env)
    finally:
        # Proton normally waits for Wine. If the launcher handed off, leave
        # active files alone and let NAGO's stale sweep recover interrupted runs.
        try:
            for _ in range(6):
                if not opti._prefix_busy(prefix):
                    opti._undeploy(gid, generation=result["gen"], wrapper=True)
                    break
                time.sleep(2)
        except OSError as exc:
            print(f"NAGO: OptiScaler cleanup deferred ({exc})", file=sys.stderr)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    sys.exit(run(sys.argv[1], sys.argv[2], sys.argv[3:]))
