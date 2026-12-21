"""Offscreen benchmark. Only isolated children import NAGO and Qt."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]


def seed(count, artwork, played):
    from nago_launcher import db
    from PIL import Image

    db.init_db()
    con = db.db_con()
    with con:
        for i in range(count):
            exe = Path.home() / f"game-{i}.exe"
            exe.touch()
            cover = ""
            if artwork:
                cover = str(db.ART_PATH / f"{i}.jpg")
                Image.new("RGB", (600, 900), (i % 256, 120, 180)).save(cover)
            con.execute("""INSERT INTO games
                (name, exe_path, game_type, proton_path, cover_path, sort_pos, env_vars)
                VALUES (?, ?, 'proton', 'GE-Proton', ?, ?, 'BENCHMARK=1')""",
                        (f"Game {i:04}", str(exe), cover, i))
        if played:
            con.execute("UPDATE games SET playtime_minutes = id * 79")
    con.close()


def measure(count, artwork, phase, start):
    import resource
    from PIL import __version__ as pillow
    import shutil
    from PyQt6.QtCore import QTimer, PYQT_VERSION_STR, qVersion
    from nago_launcher import app, launch, launch_build, runners
    from nago_launcher.common import THUMB_CACHE
    from nago_launcher.game_dialog import GameDialog
    from nago_launcher.pages import SettingsDialog

    # NAGO installs a recovery hook on import. A Qt callback exception must
    # fail a benchmark immediately instead of leaving a partial sample.
    def fail(kind, value, tb):
        sys.__excepthook__(kind, value, tb)
        os._exit(1)

    sys.excepthook = fail
    metrics = {}
    grid = phase in ("grid-full", "grid-pool")
    if grid:
        from virtual_grid import PooledPage, exercise
        if phase == "grid-pool":
            from nago_launcher import main_window
            main_window.LibraryPage = PooledPage
    audit = None
    if phase == "audit":
        from audit import Audit
        audit = Audit()

    def elapsed(t):
        return round((perf_counter() - t) * 1000, 4)

    def plan(page, game):
        worker = launch._LaunchPrepWorker(game, page.config)
        results = []
        worker.ready.connect(results.append)
        worker.run()
        p = launch_build.new_plan(page.lifecycle, game, results[0])
        launch_build.fill_plan(page.lifecycle, p)
        if p.env.get("BENCHMARK") != "1" or game["exe_path"] not in p.cmd:
            raise RuntimeError("Unexpected launch plan")

    def exercises(win):
        page = win.library_page
        if len(page._all_games) != count or (phase != "grid-pool" and len(page._cards) != count):
            raise RuntimeError("Incomplete library")
        if artwork and (not page._thumb_wanted or any(
                not page._cards[gid]._has_cover for gid in page._thumb_wanted if gid in page._cards)):
            raise RuntimeError("Missing buffered artwork")
        if artwork and phase in ("warm", "grid-full", "grid-pool") and len(list(THUMB_CACHE.glob("*.png"))) != count:
            raise RuntimeError("Incomplete thumbnail cache")
        metrics["settled_ms"] = elapsed(start)
        metrics["rss_mib"] = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
        if grid:
            exercise(win, metrics, artwork)
            Path("result.json").write_text(json.dumps(dict(metrics=metrics, qt=qVersion(),
                                                           pyqt=PYQT_VERSION_STR, pillow=pillow)))
            app.QApplication.quit()
            return
        if audit:
            audit.exercise(win)
            app.QApplication.quit()
            return
        game = page._all_games[0]
        # Only expose inert runner paths after startup. Never execute a plan.
        original = shutil.which
        def runner_lookup(name, *a, **kw):
            return "/fixture/wine" if name == "wine" else original(name, *a, **kw)

        def open_settings():
            page = win.settings_page
            page.revert()
            page.v2_restyle()
            page._v2_go("gen")
            return SettingsDialog(page, win)

        runners.find_umu_run = lambda: "/fixture/umu-run"
        wine = dict(game, proton_path=runners.SYSTEM_WINE_SENTINEL, is_tool=1)
        for state in ("first", "repeat"):
            shutil.which = runner_lookup
            for name, entry in (("umu", game), ("wine", wine)):
                t = perf_counter()
                plan(page, entry)
                metrics[f"{name}_{state}_ms"] = elapsed(t)
            shutil.which = original
            for name, factory in (
                ("add", lambda: GameDialog(win.config, parent=win)),
                ("edit", lambda: GameDialog(win.config, dict(game), win)),
                ("settings", open_settings),
            ):
                t = perf_counter()
                dialog = factory()
                dialog.show()
                metrics[f"{name}_{state}_ms"] = elapsed(t)
                dialog.reject()
                if name == "settings":
                    win.settings_page.setParent(win)
                    win.settings_page.hide()
                dialog.deleteLater()
                app.QApplication.processEvents()
        metrics["peak_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        Path("result.json").write_text(json.dumps(dict(metrics=metrics, qt=qVersion(),
                                                       pyqt=PYQT_VERSION_STR, pillow=pillow)))
        if phase == "cold" and artwork:
            # Prime offscreen rows only after all cold measurements are saved.
            from nago_launcher.art_workers import ThumbnailWorker
            w, h, radius, dpr, scrim = page._thumb_spec
            tasks = [(g["id"], g["cover_path"]) for g in page._all_games]
            ThumbnailWorker(tasks, w, h, radius, dpr, 0, scrim).run()
        app.QApplication.quit()

    class Window(app.MainWindow):
        def _after_first_frame(self):
            metrics["frame_ms"] = elapsed(start)
            page = self.library_page
            if audit:
                audit.instrument(page)
            reload_page = page.reload

            def timed_reload(*args, **kwargs):
                t = perf_counter()
                reload_page(*args, **kwargs)
                metrics["rebuild_ms"] = elapsed(t)
                page.reload = reload_page
                if audit:
                    audit.after_reload(page, metrics["rebuild_ms"])
                    QTimer.singleShot(0, audit.on_turn)

            page.reload = timed_reload
            super()._after_first_frame()

        @property
        def settings_page(self):
            page = super().settings_page
            if "ready_ms" not in metrics:
                metrics["ready_ms"] = elapsed(start)
                metrics["settings_build_ms"] = self._settings_build_ms
                QTimer.singleShot(0, self.check_ready)
            return page

        def check_ready(self):
            if not self.library_page.thumbnails_busy():
                exercises(self)
            else:
                QTimer.singleShot(5, self.check_ready)

    class Emitter:
        # Skip the single-instance socket and terminal capture.
        class raise_window:
            @staticmethod
            def connect(callback):
                pass

        def listen(self):
            pass

    app.MainWindow = Window
    app.sweep_orphan_comets = lambda: None
    status = app._run_app(Emitter())
    os._exit(status)


def child():
    # The parent creates a new private home per pair. Refuse an ordinary shell.
    if Path.home() != Path.cwd() or not Path(".nago-benchmark").is_file():
        raise RuntimeError("Expected disposable benchmark directory")
    sys.path.insert(0, str(ROOT))
    def offline(event, args):
        if event == "socket.connect":
            raise OSError("Offline benchmark")
    sys.addaudithook(offline)
    count, artwork, phase, start = json.loads(os.environ["NAGO_BENCH"])
    if phase == "seed":
        seed(count, artwork, os.environ.get("NAGO_PLAYED") == "1")
    else:
        measure(count, artwork, phase, start)


def pair(count, artwork, *, audit=False, played=False, grid_order=None, scale=1):
    with tempfile.TemporaryDirectory() as home:
        root = Path(home)
        (root / ".nago-benchmark").touch()
        env = dict(HOME=home, XDG_DATA_HOME=home+"/data", XDG_CACHE_HOME=home+"/cache",
                   XDG_CONFIG_HOME=home+"/config", QT_QPA_PLATFORM="offscreen",
                   QT_SCALE_FACTOR=str(scale), PATH=home+"/bin", LANG="C.UTF-8", PYTHONHASHSEED="0")
        if played:
            env["NAGO_PLAYED"] = "1"
        phases = ("seed", "audit") if audit else ("seed", "cold", "warm")
        if grid_order:
            phases = ("seed",) + (("cold",) if artwork else ()) + tuple(grid_order)
        for phase in phases:
            env["NAGO_BENCH"] = json.dumps([count, artwork, phase, perf_counter()])
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child"],
                                    cwd=root, env=env, capture_output=True, text=True, timeout=90)
            if result.returncode:
                raise RuntimeError(result.stderr[-2000:] + result.stdout[-500:])
            if phase != "seed":
                path = root / "result.json"
                yield phase, json.loads(path.read_text())
                path.unlink()


def summarize(samples):
    summary = {}
    for key in samples[0]:
        values = [s[key] for s in samples]
        median = statistics.median(values)
        mad = statistics.median(abs(x - median) for x in values)
        summary[key] = dict(median=median, mad=mad, minimum=min(values), maximum=max(values))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--sizes", nargs="+", type=int, default=[50, 250, 500])
    parser.add_argument("--covers", nargs="+", type=int, default=[50], help="library sizes with covers, 0 to skip")
    parser.add_argument("--played", action="store_true", help="give every game a playtime badge")
    parser.add_argument("--output", type=Path, default=Path("benchmark.json"))
    args = parser.parse_args()
    if min([args.runs, *args.sizes]) < 1 or min(args.covers) < 0:
        parser.error("Use positive sizes and runs, and nonnegative covers")
    def read(path):
        return Path(path).read_text().strip() if Path(path).exists() else "unknown"
    sources = sorted((ROOT / "nago_launcher").rglob("*.py"))
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()
    report = dict(python=platform.python_version(), system=platform.platform(),
                  cpu=next((x.split(":")[-1].strip() for x in read("/proc/cpuinfo").splitlines()
                            if x.startswith("model name")), platform.machine()),
                  cpu_max=read("/sys/fs/cgroup/cpu.max"), memory_max=read("/sys/fs/cgroup/memory.max"),
                  source_sha256=digest, runs=args.runs, cases={})
    cases = [(size, False) for size in args.sizes]
    cases.extend((size, True) for size in args.covers if size)
    for size, art in cases:
        for i in range(args.runs):
            print(f"{size} games, covers={art}, pair {i+1}/{args.runs}", flush=True)
            for phase, result in pair(size, art, played=args.played):
                report.update(qt=result["qt"], pyqt=result["pyqt"], pillow=result["pillow"])
                key = f"{size}-{'covers' if art else 'plain'}-{phase}"
                if args.played:
                    key += "-played"
                case = report["cases"].setdefault(key, dict(samples=[]))
                case["samples"].append(result["metrics"])
                case["summary"] = summarize(case["samples"])
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        child()
    else:
        main()
