"""GOG login (OAuth) and comet, the GOG Galaxy communication service, plus the upscaler log pump."""

import json
import os
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .config import get_setting
from .common import _requests, TOOLS_HOME
from .logs import _NAGOLog


# ── comet — GOG Galaxy Communication Service (multiplayer / achievements) ─────
# https://github.com/imLinguin/comet — a Rust reimplementation of the Galaxy
# Communication Service. GOG games built on the Galaxy SDK talk to it over
# 127.0.0.1:9977; without it, multiplayer titles fall back to LAN-only.
#
# Fully self-contained inside NAGO's tools dir, same as ludusavi. comet has no
# --config flag, so the only lever is its two XDG reads (verified against
# comet src/paths.rs — these are the ONLY env vars the binary reads for paths):
#   XDG_DATA_HOME   -> <root>/comet/{gameplay,redist,workarounds}
#   XDG_CONFIG_HOME -> <root>/comet/config.toml
# Both are set in comet's spawn environment so nothing lands in ~/.config or
# ~/.local/share. comet appends its own "comet" segment to whatever root it is
# given, hence the doubled path element under xdg/ — that is comet's join, not
# a NAGO bug, and working around it would need symlinks.
COMET_HOME        = TOOLS_HOME / "comet"
COMET_BIN         = COMET_HOME / "comet"          # renamed from the release asset
COMET_CREDS       = COMET_HOME / "credentials.json"   # chmod 0600, see _gog_write_creds
COMET_XDG_DATA    = COMET_HOME / "xdg" / "data"
COMET_XDG_CONFIG  = COMET_HOME / "xdg" / "config"
COMET_PORT        = 9977   # hardcoded in comet main.rs; bind failure is fatal there
COMET_IDLE_WAIT   = 15     # seconds comet waits with no clients before --quit fires

# ── GOG OAuth ────────────────────────────────────────────────────────────────
# GOG has no public API programme. These are GOG Galaxy's own OAuth client
# credentials, published in plaintext in every open-source GOG client
# (verified against Heroic-Games-Launcher/heroic-gogdl gogdl/auth.py and
# sharkwouter/minigalaxy minigalaxy/api.py — both use the same pair, and both
# support exactly two grant types: authorization_code and refresh_token).
# There is no password grant; the login page must be opened in a browser.
GOG_CLIENT_ID     = "46899977096215655"
GOG_CLIENT_SECRET = "9d85c43b1482497dbbce61f6e4aa173a433796eeae2ca8c5f6129f2dc4de46d9"
GOG_TOKEN_URL     = "https://auth.gog.com/token"
# redirect_uri is registered against Galaxy's OAuth client and cannot be changed,
# which is why a loopback listener is impossible and the code must be pasted.
GOG_REDIRECT_URI  = "https://embed.gog.com/on_login_success?origin=client"
# Literal rather than urlencode()d at import time so it stays byte-identical to
# the URL documented in comet's README.
GOG_LOGIN_URL = (
    "https://login.gog.com/auth?client_id=" + GOG_CLIENT_ID +
    "&layout=galaxy"
    "&redirect_uri=https%3A%2F%2Fembed.gog.com%2Fon_login_success%3Forigin%3Dclient"
    "&response_type=code"
)
# Authorization codes observed at 192 chars, charset [A-Za-z0-9_-]. Matches both
# a full pasted redirect URL and a bare code.
GOG_CODE_RE = re.compile(r"(?:code=)?([A-Za-z0-9_-]{20,})")
# Strict form used ONLY by the clipboard watcher. GOG_CODE_RE above is
# deliberately loose so a hand-paste of a bare code works; the watcher must be
# the opposite — it sees everything the user copies, so it only reacts to an
# unmistakable GOG redirect URL and ignores every other clipboard change.
GOG_REDIRECT_RE = re.compile(
    r"https://embed\.gog\.com/on_login_success\?[^\s]*\bcode=([A-Za-z0-9_-]{20,})")


class GOGAuthError(Exception):
    """Raised for any failure in the GOG token exchange. Message is user-facing."""
    pass


def gog_extract_code(text: str):
    """Pull the authorization code out of a pasted redirect URL, or accept a
    bare code. Returns None when nothing plausible is found."""
    if not text:
        return None
    m = GOG_CODE_RE.search(text.strip())
    return m.group(1) if m else None


# Concurrent Play clicks can share a refresh. Sign-out must never wait on HTTP.
_refresh_lock = threading.Lock()
_credentials_lock = threading.Lock()


def _gog_write_creds(data: dict) -> dict:
    """Stamp, persist and lock down a token response.

    loginTime + expires_in is what gog_tokens() uses to decide on refresh, and
    mirrors what gogdl writes, so a NAGO-written file stays readable by other
    tooling that expects Heroic's shape.
    """
    data["loginTime"] = time.time()
    COMET_CREDS.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp files are private from the start, and replacing in one step means
    # a crash mid-write can't log the player out.
    fd, tmp = tempfile.mkstemp(dir=COMET_CREDS.parent, prefix=".credentials-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, COMET_CREDS)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return data


def _gog_token_request(**params) -> dict:
    """One call to GOG's token endpoint. Raises GOGAuthError on any failure."""
    params.setdefault("client_id", GOG_CLIENT_ID)
    params.setdefault("client_secret", GOG_CLIENT_SECRET)
    try:
        resp = _requests().get(GOG_TOKEN_URL, params=params, timeout=15)
    except Exception as e:
        raise GOGAuthError(f"Could not reach GOG ({type(e).__name__}).")
    if resp.status_code == 400:
        # GOG returns 400 for an expired/reused code and for a dead refresh token.
        raise GOGAuthError("GOG rejected the request — the code or session has expired.")
    if not resp.ok:
        raise GOGAuthError(f"GOG returned HTTP {resp.status_code}.")
    try:
        data = resp.json()
    except ValueError:
        raise GOGAuthError("GOG returned a malformed response.")
    if "refresh_token" not in data:
        raise GOGAuthError("GOG's response contained no refresh token.")
    return data


def gog_login(code: str) -> dict:
    """Exchange a one-time authorization code for tokens and persist them."""
    data = _gog_token_request(
        grant_type="authorization_code",
        code=code,
        redirect_uri=GOG_REDIRECT_URI,
    )
    with _credentials_lock:
        return _gog_write_creds(data)


def _stored_tokens():
    try:
        data = json.loads(COMET_CREDS.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "refresh_token" in data else None


def _needs_refresh(data):
    # Leave enough time for comet to use the access token.
    return time.time() >= data.get("loginTime", 0) + data.get("expires_in", 3600) - 60


def gog_refresh_due() -> bool:
    """Only overlap login with display setup if it would require HTTP."""
    with _credentials_lock:
        data = _stored_tokens()
    try:
        return bool(data and _needs_refresh(data))
    except (TypeError, ValueError):
        return False  # spawn_comet handles malformed credentials after the hook


def gog_tokens():
    """Current GOG credentials, refreshed if stale. None when not logged in.

    comet reads the Galaxy entry read-only — it uses the refresh token as a
    minting key for per-game tokens and never rotates the Galaxy one (verified
    in comet src/main.rs + api/handlers/communication_service.rs) — so NAGO's
    stored copy cannot be invalidated behind its back.

    The access token is NOT dead weight: comet hands it to the notification
    pusher websocket (main.rs:312), which carries friend status and game
    invites. A stale one silently costs invites, hence the refresh.

    Note the refresh deliberately omits without_new_session=1. gogdl only sends
    that when minting a game-scoped token, never for the Galaxy client itself.
    """
    with _refresh_lock:
        with _credentials_lock:
            data = _stored_tokens()
        if not data or not _needs_refresh(data):
            return data
        fresh = _gog_token_request(
            grant_type="refresh_token",
            refresh_token=data["refresh_token"],
        )
        with _credentials_lock:
            # Settings may have signed out or switched accounts during HTTP.
            if _stored_tokens() != data:
                return None
            return _gog_write_creds(fresh)


def gog_is_logged_in() -> bool:
    """Cheap presence check for UI state. Does not validate against GOG."""
    with _credentials_lock:
        return _stored_tokens() is not None


def gog_logout() -> None:
    """Drop stored credentials. Does not revoke server-side — that is done from
    GOG's account page."""
    try:
        with _credentials_lock:
            COMET_CREDS.unlink()
    except OSError:
        pass


def _comet_log_pump(proc):
    """Drain comet's stderr into the comet log tab. Daemon thread.

    Without this, switching stderr from DEVNULL to PIPE would deadlock comet as
    soon as the pipe buffer filled. Ends on EOF, which happens when comet exits.
    """
    try:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            if line:
                _NAGOLog.comet(line)
    except Exception as e:
        _NAGOLog.comet(f"[nago] stopped reading comet output: {e}")
    finally:
        try:
            proc.stderr.close()
        except Exception:
            pass
        # EOF on stderr means comet is exiting, but it may not be reaped yet —
        # poll() would report None. Brief wait for the real status. Racing
        # _comet_reap's wait() is safe; Popen.wait is internally locked and the
        # loser reads the cached returncode.
        try:
            rc = proc.wait(timeout=5)
        except Exception:
            rc = proc.poll()
        _NAGOLog.comet(f"[nago] comet exited (rc={rc})")


def _parse_upscale_crop(value) -> tuple[int, int, int, int]:
    """Stored upscaler crop "top,bottom,left,right" -> four ints.

    "" (the default), malformed text or negative numbers give zeros, so a bad
    value can only mean "no crop", never a broken upscaler command line.
    Missing trailing parts count as 0, so "20" is the same as "20,0,0,0".
    """
    parts = [p.strip() for p in str(value or "").split(",")][:4]
    out = []
    for p in parts:
        try:
            out.append(max(0, int(p)))
        except ValueError:
            out.append(0)
    out += [0] * (4 - len(out))
    return tuple(out)


def _upscaler_log_pump(proc, game_name: str, max_lines: int = 200):
    """Drain rt-upscaler output into the Last Launch log. Daemon thread.

    The upscaler runs with --quiet, so normally nothing arrives here — only
    errors and tracebacks. Lines are tagged with the game name because the
    Last Launch log is cleared per launch and an older game's upscaler can
    still be running. Capped so a misbehaving upscaler can't flood the log;
    past the cap the pipe is still drained (otherwise the child would block).
    Normal exits (0, or killed by NAGO's SIGTERM/SIGKILL) are not logged.
    """
    tag = f"  [upscaler] {game_name}:"
    shown = 0
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            if shown < max_lines:
                _NAGOLog.launch(f"{tag} {line}")
            elif shown == max_lines:
                _NAGOLog.launch(f"{tag} (further output suppressed)")
            shown += 1
    except Exception as e:
        _NAGOLog.launch(f"{tag} stopped reading output: {e}")
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            rc = proc.wait(timeout=5)
        except Exception:
            rc = proc.poll()
        if rc not in (None, 0, -signal.SIGTERM, -signal.SIGKILL):
            _NAGOLog.launch(f"{tag} exited unexpectedly (rc={rc})")


def _comet_reap(proc, quit_grace: float = 90.0,
                sigint_grace: float = 10.0, sigterm_grace: float = 5.0):
    """Shut comet down without losing achievements. Daemon-thread only.

    comet uploads changed achievements, statistics and leaderboards in
    sync_routine(), which runs at the END of a client connection — after the
    game's socket closes (comet api/handlers.rs:284), plus on a 10s tick while
    connected. Killing comet the moment the game process exits lands squarely
    in the middle of that upload, so anything unlocked since the last tick is
    lost.

    comet handles exactly one signal: SIGINT (tokio::signal::ctrl_c in
    main.rs). That cancels its shutdown token, breaks the accept loop and
    awaits the handlers, which lets sync_routine finish. SIGTERM has NO
    handler and hits Rust's default — instant death, no sync. So SIGINT first,
    always.

    Escalation:
      1. Wait for comet to exit on its own. If a client ever connected, --quit
         does this having already synced, so this branch is the normal path and
         no signal is ever sent.

         quit_grace is 90s from a hardware measurement, not a guess: on a real
         BG3 session the game disconnected at 05:08:33 and comet finished at
         05:09:18 — 45 seconds later, which is COMET_IDLE_WAIT (15s) plus the
         notifications-pusher websocket teardown. The original 45s landed
         exactly on that boundary with no margin. A never-connected comet now
         idles 90s before SIGINT, which costs nothing: it burns no CPU and
         holds a port nothing else wants.
      2. SIGINT — graceful, sync still runs. Reached when comet never had a
         client (ever_connected stays false, --quit can never fire) or when it
         is wedged.
      3. SIGTERM, then SIGKILL. Last resort; nothing left to lose by then.
    """
    try:
        proc.wait(timeout=quit_grace)
        return                       # exited on its own — synced cleanly
    except Exception:
        pass
    for sig, grace in ((signal.SIGINT, sigint_grace),
                       (signal.SIGTERM, sigterm_grace)):
        try:
            proc.send_signal(sig)
        except Exception:
            return                   # already gone
        try:
            proc.wait(timeout=grace)
            return
        except Exception:
            continue
    try:
        proc.kill()
    except Exception:
        pass


def _runs(pid, target: Path) -> bool:
    try:
        return Path(f"/proc/{pid}/exe").resolve() == target
    except OSError:
        return False   # process died mid-scan, or not ours to read


def _comets(target: Path) -> list:
    return [int(entry.name) for entry in Path("/proc").iterdir()
            if entry.name.isdigit() and _runs(entry.name, target)]


def _of_another_nago(pid: int) -> bool:
    """Whether a different, live NAGO started this process. After a crash the
    parent is the system's service manager instead."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        parent = int(stat.rsplit(")", 1)[1].split()[1])
        if parent == os.getpid():
            return False
        args = Path(f"/proc/{parent}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError, IndexError):
        return False
    return any(a == b"nago_launcher" or a.rsplit(b"/", 1)[-1] == b"nago.py" for a in args)


def _wait_for_closing_nago(seconds: float = 9.0) -> None:
    """A NAGO that is quitting still holds comet's port while achievements
    upload. That comet no longer takes games, so don't reuse it."""
    deadline = time.monotonic() + seconds
    target = COMET_BIN.resolve()
    while any(map(_of_another_nago, _comets(target))) and time.monotonic() < deadline:
        time.sleep(0.1)


def sweep_orphan_comets(grace: float = 3.0) -> int:
    """Stop any process running NAGO's own comet binary. Returns the count.
    SIGINT first, so comet can still sync achievements (see _comet_reap).

    Identity is the resolved executable path, NOT the process name. `killall
    comet` would match Heroic's bundled comet (Heroic spawns one for GOG
    launches), a hand-run comet, and Lutris's — killing a service belonging to
    a running game NAGO has nothing to do with. Matching COMET_BIN via
    /proc/<pid>/exe cannot: those are different files, even when identically
    named.

    Only catches escapees. Tracked instances are stopped by _stop_comet long
    before this runs. One whose NAGO is still alive is left alone: NAGO can be
    opened again while the last one is still waiting for comet's upload.
    """
    try:
        target = COMET_BIN.resolve()
    except OSError:
        return 0
    if not COMET_BIN.exists():
        return 0

    def ours(pid) -> bool:
        return _runs(pid, target)

    victims = [pid for pid in _comets(target) if not _of_another_nago(pid)]

    for pid in victims:
        try:
            os.kill(pid, signal.SIGINT)
        except OSError:
            pass
    if victims:
        # Only as long as it takes: this runs before the window opens.
        deadline = time.monotonic() + grace
        while (left := [pid for pid in victims if ours(pid)]) and time.monotonic() < deadline:
            time.sleep(0.05)
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        _NAGOLog.session(
            f"[comet] swept {len(victims)} orphaned instance(s): {victims}")
    return len(victims)


def comet_port_in_use() -> bool:
    """True when something already holds 127.0.0.1:9977.

    comet binds that port with an .expect() in main.rs — a second instance
    aborts rather than degrading, so this check is mandatory, not cosmetic. A
    hand-run comet in a terminal is the common case.
    """
    try:
        with socket.create_connection(("127.0.0.1", COMET_PORT), timeout=0.2):
            return True
    except OSError:
        return False


def spawn_comet(config: dict):
    """Start comet for a GOG launch. Returns (proc_or_None, warning_or_'').

    Fail-soft by design: every failure returns a warning string and lets the
    game launch anyway. comet only adds online features — a missing binary or
    a stale token must never block someone starting a single-player game.

    The launching controller reaps only instances it owns. A running
    instance already has credentials and owns the fixed SDK port.

    XDG_DATA_HOME / XDG_CONFIG_HOME are redirected into TOOLS_HOME so comet's
    gameplay DB, downloaded redistributables and config stay inside NAGO
    (comet appends its own 'comet' segment to each root — see src/paths.rs).
    """
    if not COMET_BIN.exists():
        return None, "comet is not installed — see Settings > Tools."

    username = (get_setting("comet_username", config) or "").strip()
    if not username:
        return None, "comet needs a player name — set one in Settings > Tools, under comet."

    # Avoid a network token refresh when a second instance cannot bind.
    if comet_port_in_use():
        _wait_for_closing_nago()
    if comet_port_in_use():
        return None, ""

    try:
        tokens = gog_tokens()
    except GOGAuthError as e:
        return None, f"comet skipped — {e}"
    if not tokens:
        return None, "comet skipped — not signed in to GOG (Settings > Tools, under comet)."

    # comet .expect()s all three args but only checks they are PRESENT — an
    # empty string passes and then fails later as an opaque auth error with no
    # useful message. Validate content here instead.
    access_token  = str(tokens.get("access_token", "")).strip()
    refresh_token = str(tokens.get("refresh_token", "")).strip()
    user_id       = str(tokens.get("user_id", "")).strip()
    if not (access_token and refresh_token and user_id):
        _missing = ", ".join(n for n, v in (("access token", access_token),
                                            ("refresh token", refresh_token),
                                            ("user id", user_id)) if not v)
        return None, (f"comet skipped — stored GOG credentials are incomplete "
                      f"({_missing}). Sign in again under Settings > Tools, under comet.")

    # A sign-in refresh may have overlapped another game's comet startup.
    if comet_port_in_use():
        return None, ""

    # Guarded: these sat outside the try below, so an OSError here propagated
    # out of spawn_comet and aborted the whole launch — the one thing this
    # function promises never to do.
    try:
        COMET_XDG_DATA.mkdir(parents=True, exist_ok=True)
        COMET_XDG_CONFIG.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return None, f"comet skipped — could not create its data dirs ({e})."
    env = os.environ.copy()
    env["XDG_DATA_HOME"]   = str(COMET_XDG_DATA)
    env["XDG_CONFIG_HOME"] = str(COMET_XDG_CONFIG)
    # Pin comet's idle-exit timer instead of inheriting its default, so the
    # first half of _comet_reap's quit_grace window is a known quantity rather
    # than something upstream can change under us.
    env["COMET_IDLE_WAIT"] = str(COMET_IDLE_WAIT)
    cmd = [
        str(COMET_BIN),
        "--access-token",  access_token,
        "--refresh-token", refresh_token,
        "--user-id",       user_id,
        "--username",      username,
        "--quit",
    ]
    # comet logs everything to stderr (Builder::from_env(...).target(Target::Stderr)),
    # so DEVNULL threw away every diagnostic it produced — an auth failure and a
    # crash looked identical from NAGO. Piped into the comet log tab instead.
    #
    # The reader thread is MANDATORY, not a nicety: with a pipe and nobody
    # draining it, comet blocks the moment the 64K buffer fills.
    _NAGOLog.clear_comet()   # only ever hold the current run, never stale output
    try:
        proc = subprocess.Popen(
            cmd, env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except Exception as e:
        return None, f"comet failed to start — {e}"
    threading.Thread(target=_comet_log_pump, args=(proc,), daemon=True).start()
    return proc, ""


# Selector value meaning "let umu use its UMU-Proton default (no PROTONPATH set)".
# Distinct from "" so the launch-path `or` fallthrough can't swallow an intentional
# UMU-Proton choice — see ProtonComboBox._fill_combo for the full rationale.
UMU_DEFAULT_SENTINEL = "__umu_default__"
SYSTEM_WINE_SENTINEL = "__system_wine__"


def proton_supports_winetricks(proton_value: str) -> bool:
    """Whether a Proton selection works with umu's `winetricks` verb.

    umu's winetricks integration requires a Proton that bundles protonfixes —
    UMU-Proton, GE-Proton, Proton-CachyOS, Proton-EM, etc. Plain Valve Proton
    (Proton Experimental / Proton 9.0 / Hotfix, installed by Steam) does NOT, and
    `umu-run winetricks` against it fails or hangs.

    We discriminate by PATH, not name: Steam installs official Proton under
    steamapps/common, while every winetricks-capable build lives in
    compatibilitytools.d, umu's own dir, a system path, or a manual location.
    This avoids a name allowlist that would go stale as new community builds appear.

    Auto options (UMU-Proton sentinel, GE-Proton codename) are capable by definition.
    Anything not clearly Valve-in-steamapps/common is treated as capable, so a custom
    or unknown build is never wrongly blocked — the only hard 'no' is detected Valve
    official Proton, which is the case that actually breaks.
    """
    val = (proton_value or "").strip()
    if val == SYSTEM_WINE_SENTINEL:
        # Not actually a umu/protonfixes question here — system Wine runs
        # winetricks natively, no umu wrapper involved at all. Capable by
        # definition; see the native-Wine branch in _get_prefix_tool_env.
        return True
    if val in ("", UMU_DEFAULT_SENTINEL, "GE-Proton"):
        return True  # auto-managed UMU/GE — always capable
    # Normalise to path parts and look for a steamapps/common segment pair.
    try:
        parts = [p.lower() for p in Path(val).parts]
    except Exception:
        return True  # unparseable → don't block
    for i in range(len(parts) - 1):
        if parts[i] == "steamapps" and parts[i + 1] == "common":
            return False  # Valve official Proton install location
    return True
