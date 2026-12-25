"""_NAGOThread, the base class for every background worker, and what quitting
has to know about background work."""

import threading

from PyQt6.QtCore import QMetaMethod, QThread

from .logs import _NAGOLog


class FinishThread(threading.Thread):
    """A plain thread that quitting waits for, such as a removal: the game is
    already gone from NAGO, so folders left halfway would stay for good."""
    _open: set = set()

    def __init__(self, target):
        super().__init__(target=target, daemon=True)

    def start(self):
        FinishThread._open.add(self)
        try:
            super().start()
        except RuntimeError:
            FinishThread._open.discard(self)
            raise

    def run(self):
        try:
            super().run()
        finally:
            FinishThread._open.discard(self)


def quit_must_wait() -> bool:
    return _NAGOThread.saves_busy() or bool(FinishThread._open)


class _NAGOThread(QThread):
    """Common base for every background QThread in NAGO.

    Exists for two reasons, both driven by a recurring fatal-abort crash:
    Qt calls qFatal() (which aborts the whole process) if a QThread C++ object
    is destroyed while the thread is still running. NAGO hit this repeatedly
    when a dialog that owned a worker was closed mid-request — the worker's
    only Python reference died with the dialog, Python GC'd it while it was
    still running, and Qt aborted. Surgical per-dialog fixes kept missing
    sibling cases, so the guard lives here instead, once, for all workers.

    (1) Lifecycle logging. Every worker logs start / finish / orphan-park to
        the Session log (and stderr, so it survives an abort in the terminal
        even though the in-memory buffer dies with the process). The class
        name is in every line — the thing the stripped C++ crash stacks could
        never tell us, which is why blind diagnosis kept failing.

    (2) A class-level keepalive + a stop_safely() helper. If a worker is still
        running when its owner wants to go away, stop_safely() disconnects it,
        asks it to quit, waits briefly, and — if it won't stop in time —
        parks it in a class-level set so it outlives the owner and finishes
        detached, rather than being destroyed mid-run (which is the abort).
        Disconnect-first makes the detached finish harmless.

    Subclasses override run() exactly as before. They get logging for free.
    To also get crash-proof teardown, owners call worker.stop_safely() on
    close instead of bare deleteLater()/letting the reference drop.
    """

    # Every worker that is currently running holds a reference here, added in
    # start() and removed on finished. This is the safety net: a running worker
    # is always referenced by this set, so it can never be garbage-collected
    # mid-run even if its owner is destroyed — which is the condition that
    # aborts the process. Class-level / module-lifetime on purpose.
    _running: set = set()
    # True on a worker that writes a save backup or restores one: quitting
    # waits for it (MainWindow.closeEvent), a cut-off restore mixes two saves.
    writes_saves: bool = False
    # Set on a worker that runs an installer or tool in a prefix: its name, for
    # the question before quitting.
    program: str = ""

    @classmethod
    def programs(cls) -> list:
        return sorted(w.program for w in _NAGOThread._running if w.program)

    @classmethod
    def saves_busy(cls) -> bool:
        return any(w.writes_saves for w in _NAGOThread._running)

    _log_lifecycle: bool = True  # set False on bulk workers to suppress start/finish noise

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Log start/finish from signals rather than wrapping run(), so it works
        # no matter how the subclass starts itself (start() vs a helper method).
        self.started.connect(self._log_started)
        self.finished.connect(self._log_finished)

    def _cls(self) -> str:
        return type(self).__name__

    def _log_started(self):
        if not self.__class__._log_lifecycle:
            return
        try:
            _NAGOLog.session(f"[thread] {self._cls()} started")
        except Exception:
            pass

    def _log_finished(self):
        if not self.__class__._log_lifecycle:
            return
        try:
            _NAGOLog.session(f"[thread] {self._cls()} finished")
        except Exception:
            pass

    def start(self, *args, **kwargs):
        """The actual global guard — register this worker as running so it can
        never be garbage-collected mid-run.

        The crash is always the same shape: a worker is start()ed, its owner
        (a dialog, a page) keeps the only reference, and when that owner is
        destroyed while the worker is still running, Python collects the
        worker's wrapper and Qt's ~QThread aborts the process. Dozens of call
        sites use `worker.finished.connect(worker.deleteLater)` + `start()`,
        and every one is a latent instance of this. Guarding each teardown site
        by hand kept missing siblings.

        Instead: the moment ANY worker starts, it adds itself to a module-level
        registry and stays there until it actually finishes. While running it
        is therefore always referenced by the registry, independent of whatever
        the owner does — so the owner dying can no longer leave a running thread
        with a zero refcount. On finished, it removes itself and is collected
        normally. This needs no cooperation from call sites, touches nothing
        about how workers do their work, and cannot itself crash (it only
        adds/removes from a set at start and finish). It is the global fix the
        per-site teardowns were only approximating."""
        _NAGOThread._running.add(self)
        try:
            self.finished.connect(self._unregister)
            super().start(*args, **kwargs)
        except Exception:
            self._unregister()
            raise

    def _unregister(self):
        _NAGOThread._running.discard(self)

    def start_or_fail(self, on_failed):
        """Route synchronous start failures through the owner's normal recovery."""
        try:
            self.start()
        except (RuntimeError, OSError) as exc:
            _NAGOLog.session(f"[error] Cannot start {self._cls()}: {exc}")
            on_failed(f"Could not start background work ({type(exc).__name__}). Try again.")
            self.deleteLater()
            return False
        return True

    def stop_safely(self, grace_ms: int = 1500):
        """Disconnect, ask to quit, wait briefly; if still running, park so it
        outlives the caller and can never be destroyed mid-run. Safe to call
        from a UI thread (the wait is short and capped). Idempotent.

        Note: with the start()-time registry above, a worker is already safe
        from mid-run GC without this being called — but stop_safely() is still
        the right thing to call on an owner's close, because it actively asks
        the worker to stop and disconnects its signals so stale results don't
        fire into a half-torn-down owner. The two work together: stop_safely()
        is the polite shutdown, the registry is the safety net under it."""
        # Disconnect signal by signal: a bare QObject.disconnect() is a
        # wildcard that also hits destroyed(), which Qt warns about
        # ("wildcard call disconnects from destroyed signal").
        try:
            mo = self.metaObject()
            for i in range(QThread.staticMetaObject.methodCount(), mo.methodCount()):
                m = mo.method(i)
                if m.methodType() != QMetaMethod.MethodType.Signal:
                    continue
                try:
                    getattr(self, bytes(m.name()).decode()).disconnect()
                except (TypeError, RuntimeError, AttributeError):
                    pass
            for sig in (self.started, self.finished):
                try:
                    sig.disconnect()
                except (TypeError, RuntimeError):
                    pass
        except Exception:
            pass
        # disconnect() above also dropped the finished→_unregister link, so make
        # sure the registry still releases this worker when it eventually ends.
        try:
            self.finished.connect(self._unregister)
        except Exception:
            pass
        try:
            if not self.isRunning():
                self._unregister()
                self.deleteLater()
                return
            self.quit()
            if self.wait(grace_ms):
                self._unregister()
                self.deleteLater()
                return
            try:
                _NAGOLog.session(
                    f"[thread] {self._cls()} still running at teardown — parked "
                    f"(outlives owner, finishes detached)"
                )
            except Exception:
                pass
            # Registry already holds it; nothing more needed to keep it alive.
        except Exception:
            pass
