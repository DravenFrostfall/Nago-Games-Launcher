"""Background graphics detection and API history for tracked sessions."""

import re
import threading
import time

from ..logs import _NAGOLog
from ..db import db_con
from ..processes import (
    _DX_APIS, _DX_DDRAW_SETTLED, _DX_RULES, _DX_SCAN_AT, _dx_scan_maps, _proc_tree_pids,
    _steam_app_pids,
)


class GraphicsDetection:
    def _dx_arm(self, game: dict, root) -> None:
        """Start watching a game that just came up. root: the Popen pid for a
        NAGO launch, the appid (str) for Steam. Windows runtimes only; tools
        are skipped. Every launch is checked — the answer is appended to the
        game's list, so a renderer switch shows up on the next run."""
        try:
            gt = (game.get("game_type") or "").strip().lower()
            if game.get("is_tool") or gt not in ("proton", "gog", "steam"):
                return
            # The entry's exe, as /proc shows a program name (see
            # _dx_scan_maps): Steam entries hold an appid instead.
            _exe = b"" if gt == "steam" else re.split(
                r"[\\/]", (game.get("exe_path") or "").strip())[-1].lower().encode()
            self._dx_watch[game["id"]] = {
                "steam": gt == "steam", "root": root, "exe": _exe,
                "t0": time.monotonic(), "next": 0, "sample": None,
                "busy": False, "exited": False}
        except Exception as e:
            _NAGOLog.session(f"[warn] dx watch failed for game {game.get('id')}: {e}")

    def _dx_tick(self) -> None:
        """From the poll: start any check that's due, off the UI thread."""
        now = time.monotonic()
        for gid, w in list(self._dx_watch.items()):
            if w["busy"] or w["next"] >= len(_DX_SCAN_AT):
                continue
            if now - w["t0"] < _DX_SCAN_AT[w["next"]]:
                continue
            w["busy"] = True
            last = w["next"] == len(_DX_SCAN_AT) - 1
            w["next"] += 1
            threading.Thread(target=self._dx_scan_worker, args=(gid, w, last),
                             name="nago-dx-scan", daemon=True).start()

    def _dx_scan_worker(self, gid: int, w: dict, last: bool) -> None:
        try:
            session = w.get("session")
            pids = session.alive() if session else set()
            if not pids:
                pids = (_steam_app_pids(w["root"]) if w["steam"]
                        else _proc_tree_pids(int(w["root"])))
                if session:
                    pids -= session.excluded
            w["sample"] = _dx_scan_maps(pids, w["exe"], w["sample"])
        except Exception as e:
            _NAGOLog.session(f"[warn] dx scan failed for game {gid}: {e}")
        finally:
            w["busy"] = False
        if last or w["exited"]:
            try:
                self._dx_result.emit(gid, w)
            except RuntimeError:
                pass        # page gone (app quitting)

    def _dx_finish(self, gid: int) -> None:
        """Save on exit, waiting for any pending scan to deliver its result."""
        w = self._dx_watch.get(gid)
        if w is not None:
            w["exited"] = True
            if not w["busy"]:
                self._dx_complete(gid, w)

    def _dx_complete(self, gid: int, w: dict) -> None:
        # A queued result can arrive after removal, exit or a quick relaunch.
        if self._dx_watch.get(gid) is not w:
            return
        self._dx_watch.pop(gid)
        if w["sample"]:
            self._dx_store(gid, w["sample"].api, _DX_RULES)

    def _dx_store(self, gid: int, session: str, key: str) -> None:
        """Append this session's API(s) to the game's list and make them its
        last used. Nothing seen this session: the stored answer stands."""
        now = [k for k in (session or "").split(",") if k]
        if not now:
            return
        con = None
        try:
            con = db_con()
            old = con.execute("SELECT dx_seen, dx_key FROM games WHERE id=?",
                              (gid,)).fetchone()
            was = set()
            # A list built by older rules is started over, not appended to.
            if old and (old[1] or "").split(":")[0] == key:
                was = {k for k in (old[0] or "").split(",") if k}
            # "DirectX 1–7" is the undecided 2D-or-Direct3D answer: once a run
            # with Legacy DirectX settled it, an undecided session keeps that.
            if "dx7" in now and (was & _DX_DDRAW_SETTLED):
                now = [k for k in now if k != "dx7"] + sorted(was & _DX_DDRAW_SETTLED)
            union = was | set(now)
            if union & _DX_DDRAW_SETTLED:
                union.discard("dx7")
            if union & {"gl", "vk"}:
                union.discard("glvk")       # another run settled it
            seen = ",".join(k for k, _n in _DX_APIS if k in union)
            last = ",".join(k for k, _n in _DX_APIS if k in now)
            con.execute("UPDATE games SET dx_seen=?, dx_last=?, dx_key=? WHERE id=?",
                        (seen, last, key, gid))
            con.commit()
        except Exception as e:
            _NAGOLog.session(f"[warn] dx hint save failed for game {gid}: {e}")
            return
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        self.graphics_changed.emit(gid, seen, last, key)
        _names = dict(_DX_APIS)
        _NAGOLog.session(f"[dx] game {gid}: this run "
                         + ", ".join(_names[k] for k in last.split(",") if k in _names)
                         + " · seen " + ", ".join(_names[k] for k in seen.split(",") if k in _names))
