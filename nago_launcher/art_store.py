"""Fetching, preparing and saving covers, heroes and icons.

Every picture takes the same route. An ArtJob fetches or reads it on its own
thread and writes the finished file under a unique name in covers/pending.
save_art then moves it into place, so a failed or half-written picture never
touches the current one, and two downloads never share a file.

A job belongs to one choice. Choosing again cancels it, and its result is
thrown away even if it arrives later.
"""

import io
import os
from pathlib import Path
import uuid

from PyQt6.QtCore import QObject, pyqtSignal

from . import editor_data
from .common import _img_get, _pil_image, _requests, ART_PATH
from .db import db_con, db_get_game
from .logs import _NAGOLog
from .prefix import slugify
from .threads import _NAGOThread

KINDS = ("cover", "hero", "icon")
ART_COLUMNS = ("cover_path", "hero_path", "icon_path", "cover_src", "hero_src", "icon_src",
               "banner_zoom", "banner_pos", "banner_pos_x")
PENDING = ART_PATH / "pending"

# A cover is shrunk to still fill this box. That is over twice what the
# largest card needs at 250%. Qt also refuses to open images above 256 MB.
COVER_BOX = (2000, 3000)
HERO_W = 1600        # the banner is 620 px wide: enough for 250% and some zoom
ICON_PX = 64         # crisp at the History list's 28 px up to 2x
HERO_BACK = (24, 24, 27)    # behind see-through heroes: JPEG has no transparency


class _Events(QObject):
    game = pyqtSignal(int, str)      # game id, kind: its art changed
    history = pyqtSignal(int)        # History id: its icon changed
    message = pyqtSignal(str)        # for the status bar


events = _Events()


# ── Preparing pictures ───────────────────────────────────────────────────────
def art_error(exc: BaseException) -> str:
    """A failed picture in plain words. The log gets the real error."""
    import errno
    requests = _requests()
    if isinstance(exc, requests.HTTPError):
        return "The site didn't send the picture. Try another one."
    if isinstance(exc, requests.RequestException):
        return "The download failed. Check your connection."
    if isinstance(exc, _pil_image().DecompressionBombError):
        return "That picture is too large."
    if type(exc).__name__ == "UnidentifiedImageError":
        return "That file isn't a picture NAGO can read."
    if getattr(exc, "errno", None) == errno.ENOSPC:
        return "The disk is full."
    if isinstance(exc, FileNotFoundError):
        return "That file doesn't exist."
    if isinstance(exc, PermissionError):
        return "NAGO isn't allowed to read that file."
    return "That picture couldn't be used."


def _resize(img, scale: float):
    Image = _pil_image()
    size = tuple(max(1, round(side * scale)) for side in img.size)
    return img.resize(size, Image.Resampling.LANCZOS)


def prepare(kind: str, data: bytes):
    """(finished image, file extension) for a picture of this kind."""
    Image = _pil_image()
    img = Image.open(io.BytesIO(data))
    if kind == "icon" and img.format == "ICO":
        # ICO files carry several sizes. Take the largest.
        img.size = max(img.ico.sizes(), key=lambda s: s[0] * s[1])
    img = img.convert("RGBA")
    if kind == "cover":
        scale = max(COVER_BOX[0] / img.width, COVER_BOX[1] / img.height)
        return (_resize(img, scale) if scale < 1 else img), ".png"
    if kind == "hero":
        if img.width > HERO_W:
            img = _resize(img, HERO_W / img.width)
        # Blend instead of dropping the transparency, which would show
        # whatever colour hides under the see-through parts.
        back = Image.new("RGBA", img.size, HERO_BACK + (255,))
        return Image.alpha_composite(back, img).convert("RGB"), ".jpg"
    # Small icons are enlarged too, or they'd sit tiny in the square.
    img = _resize(img, ICON_PX / max(img.size))
    canvas = Image.new("RGBA", (ICON_PX, ICON_PX), (0, 0, 0, 0))
    canvas.paste(img, ((ICON_PX - img.width) // 2, (ICON_PX - img.height) // 2))
    return canvas, ".png"


def _discard(path: str) -> None:
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as exc:
            _NAGOLog.session(f"[art] couldn't delete {path}: {exc}")


class ArtJob(_NAGOThread):
    """Turns one choice into a finished file. `choice` is ("url", u),
    ("local", path) or ("find", function returning a URL or ""). `done(job)`
    runs on the UI thread with job.path set, or job.error, or neither when
    nothing was found."""

    def __init__(self, kind: str, choice: tuple, done):
        super().__init__()
        self.kind, self.choice, self.done = kind, choice, done
        self.url = choice[1] if choice[0] == "url" else ""
        self.path = self.error = ""
        self._cancelled = False
        self.finished.connect(self._finish)

    def begin(self):
        def failed(message):
            self.error = message
            self._finish()
        self.start_or_fail(failed)
        return self

    def cancel(self):
        """Never waits: a slow download ends by itself and its file goes."""
        self._cancelled, self.done = True, None

    def run(self):
        path = None
        try:
            how, what = self.choice
            if how == "find":
                self.url = what()
                if not self.url:
                    return
            if how == "local":
                data = Path(what).read_bytes()
            else:
                reply = _img_get(self.url, timeout=30)
                reply.raise_for_status()
                data = reply.content
            if self._cancelled:
                return
            img, ext = prepare(self.kind, data)
            PENDING.mkdir(parents=True, exist_ok=True)
            path = PENDING / (uuid.uuid4().hex + ext)
            if ext == ".jpg":
                img.save(str(path), "JPEG", quality=88, optimize=True)
            else:
                img.save(str(path), "PNG")
            self.path = str(path)
        except Exception as exc:
            _NAGOLog.session(f"[art] {self.kind} failed: {type(exc).__name__}: {exc}")
            if path is not None:
                _discard(str(path))
            self.error = art_error(exc)

    def _finish(self):
        done, self.done = self.done, None
        if self._cancelled or done is None:
            _discard(self.path)
        else:
            done(self)
        self.deleteLater()


# ── Saving ───────────────────────────────────────────────────────────────────
# Downloads that finish straight into an entry, by (owner, kind). The owner is
# a game id, or ("history", id).
_jobs: dict = {}


def cancel_job(owner, kind: str) -> None:
    job = _jobs.pop((owner, kind), None)
    if job is not None:
        job.cancel()


def cancel_jobs(owner) -> None:
    """The entry is going away."""
    for kind in KINDS:
        cancel_job(owner, kind)


def _own_file(path: str) -> bool:
    """A picture in NAGO's artwork folder. Nothing else is ever deleted."""
    return bool(path) and path != "-" and ART_PATH in Path(path).parents


def _retire(old: str, new: str = "") -> None:
    """Delete a replaced picture, unless the new one took over its name."""
    if _own_file(old) and old != new:
        _discard(old)


def _forget_banner_copies(path: str) -> None:
    """The Edit banner's scaled copies. Call before the picture changes: their
    names depend on its size and date."""
    from .removal import _hero_cache_files  # late import: removal imports the widgets
    if path and path != "-":
        for copy in _hero_cache_files(path):
            _discard(str(copy))


def save_art(gid: int, kind: str, path: str, src: str = "", *, name: str = "",
             framing: "tuple | None" = None, only_if: "tuple | None" = None) -> bool:
    """Make a finished picture the game's cover, hero or icon. path "" removes
    the art. framing is the banner's (zoom, pos, pos_x) for a hero. only_if
    limits it to games whose current value is one of those.
    False if nothing changed. The finished file is then deleted."""
    cancel_job(gid, kind)
    column = f"{kind}_path"
    final = old = ""
    try:
        with editor_data.artwork_change(gid) as change:
            game = db_get_game(gid)
            if game is None:                # removed while this was downloading
                _discard(path)
                return False
            old = game[column] or ""
            if only_if is not None and old not in only_if:
                _discard(path)
                return False
            if path:
                folder = {"hero": ART_PATH / "heroes", "icon": ART_PATH / "icons"}.get(kind, ART_PATH)
                folder.mkdir(parents=True, exist_ok=True)
                final = str(folder / f"{slugify(name or game['name'])}_{gid}{Path(path).suffix}")
                if kind != "icon":
                    _forget_banner_copies(old)
                os.replace(path, final)
            # "-" is a hero removed on purpose: never fetched again by itself.
            setattr(change, column, final or ("-" if kind == "hero" else ""))
            setattr(change, f"{kind}_src", src if final else "")
            if kind == "hero" and only_if is None:
                # A zoom chosen for the old picture rarely fits a new one.
                change.banner_zoom, change.banner_pos, change.banner_pos_x = framing or (1.0, 50.0, 50.0)
    except Exception as exc:
        _NAGOLog.session(f"[art] saving the {kind} of game {gid}: {exc}")
        _discard(path)
        if final and final != old:
            _discard(final)
        events.message.emit(f"{kind.title()} not saved")
        return False
    if not final and kind != "icon":
        _forget_banner_copies(old)
    _retire(old, final)
    events.game.emit(gid, kind)
    return True


def save_history_icon(hid: int, path: str) -> bool:
    """The same for a History entry's icon."""
    owner = ("history", hid)
    cancel_job(owner, "icon")
    final = old = ""
    con = db_con()
    try:
        row = con.execute("SELECT icon_path FROM history WHERE id=?", (hid,)).fetchone()
        if row is None:
            _discard(path)
            return False
        old = row[0] or ""
        with con:
            if path:
                folder = ART_PATH / "icons"
                folder.mkdir(parents=True, exist_ok=True)
                final = str(folder / f"history_{hid}.png")
            con.execute("UPDATE history SET icon_path=? WHERE id=?", (final, hid))
            if path:
                os.replace(path, final)
    except Exception as exc:
        _NAGOLog.session(f"[art] saving the icon of History {hid}: {exc}")
        _discard(path)
        events.message.emit("Icon not saved")
        return False
    finally:
        con.close()
    _retire(old, final)
    events.history.emit(hid)
    return True


def finish_into(owner, job: ArtJob, name: str = "") -> None:
    """Save a running job's picture to this entry once it's there."""
    kind = job.kind
    cancel_job(owner, kind)
    _jobs[(owner, kind)] = job

    def landed(done):
        _jobs.pop((owner, kind), None)
        if done.error:
            events.message.emit(f"{kind.title()} not saved. {done.error}")
        elif (save_history_icon(owner[1], done.path) if isinstance(owner, tuple)
              else save_art(owner, kind, done.path, done.url, name=name)):
            events.message.emit(f"{kind.title()} saved")
    job.done = landed


def hand_over(old, new, kind: str) -> None:
    """An entry became another one while its picture was still downloading."""
    job = _jobs.pop((old, kind), None)
    if job is not None:
        finish_into(new, job)


def apply_choice(owner, kind: str, choice) -> None:
    """A choice from the art window, saved straight to the entry."""
    if not choice:
        return
    if choice[0] == "clear":
        if (save_history_icon(owner[1], "") if isinstance(owner, tuple)
                else save_art(owner, kind, "")):
            events.message.emit(f"{kind.title()} removed")
        return
    job = ArtJob(kind, choice, None)
    finish_into(owner, job)
    job.begin()


def fetch_first_hero(gid: int, stale: str, find) -> None:
    """Quietly give a game its first hero. `find` runs on the job's thread and
    returns a URL or "". Never replaces a hero, or one removed on purpose."""
    if (gid, "hero") in _jobs:
        return

    def landed(job):
        _jobs.pop((gid, "hero"), None)
        if job.path:
            save_art(gid, "hero", job.path, job.url, only_if=("", stale))
    job = _jobs[(gid, "hero")] = ArtJob("hero", ("find", find), landed)
    job.begin()


class ArtEdits:
    """Art picked in Add or Edit, held until Save. changed(kind) runs when
    something new can be shown, failed(kind, message) when a pick didn't work."""

    def __init__(self, changed, failed):
        self._changed, self._failed = changed, failed
        self._picked = {}        # kind → (file, source URL). File "" removes the art
        self._jobs = {}          # kind → ArtJob still running

    def choose(self, kind: str, choice) -> None:
        if not choice:
            return
        self._stop(kind)
        if choice[0] == "clear":
            self._put(kind, "", "")
        else:
            self._jobs[kind] = ArtJob(kind, choice, self._landed)
            self._jobs[kind].begin()

    def _stop(self, kind):
        job = self._jobs.pop(kind, None)
        if job is not None:
            job.cancel()

    def _put(self, kind, path, src):
        _discard(self._picked.get(kind, ("",))[0])
        self._picked[kind] = (path, src)
        self._changed(kind)

    def _landed(self, job):
        self._jobs.pop(job.kind, None)
        if job.error:
            self._failed(job.kind, job.error)
        else:
            self._put(job.kind, job.path, job.url)

    def path(self, kind: str, saved: str) -> str:
        """The picture to show: the pick, or else the saved one."""
        path = self._picked.get(kind, (saved,))[0] or ""
        return path if path and path != "-" and Path(path).is_file() else ""

    def src(self, kind: str, saved: str) -> str:
        """Where the picture Save would leave comes from."""
        job = self._jobs.get(kind)
        return job.url if job else self._picked.get(kind, ("", saved))[1] or ""

    def loading(self, kind: str) -> bool:
        return kind in self._jobs

    def removed(self, kind: str) -> bool:
        return kind not in self._jobs and self._picked.get(kind, (None,))[0] == ""

    def picked(self, kind: str) -> bool:
        return kind in self._picked or kind in self._jobs

    def save(self, gid: int, name: str, framing: tuple) -> None:
        """Move the picks into place. A download still running carries on and
        finishes into the game."""
        for kind, (path, src) in self._picked.items():
            save_art(gid, kind, path, src, name=name, framing=framing)
        if "hero" not in self._picked:
            try:
                with editor_data.artwork_change(gid) as change:
                    change.banner_zoom, change.banner_pos, change.banner_pos_x = framing
            except Exception as exc:
                _NAGOLog.session(f"[art] banner framing of game {gid}: {exc}")
        for job in self._jobs.values():
            finish_into(gid, job, name)
        self._picked, self._jobs = {}, {}

    def discard(self) -> None:
        for kind in list(self._jobs):
            self._stop(kind)
        for path, _src in self._picked.values():
            _discard(path)
        self._picked = {}
