"""One NAGO per user. nago.py asks here before anything big is loaded, so
opening NAGO again only takes a moment. Keep the imports in this file light."""

import os
import socket
import sys
import time

# A Linux abstract-namespace Unix socket, one name per user:
# "\0nago-launcher-<uid>". Abstract names have no file behind them, so:
#  • bind() IS the lock, and it's atomic — two NAGOs started at the same
#    moment can't both win (the old connect → unlink → bind on a file in /tmp
#    could: both saw no listener, the second unlinked the first's socket);
#  • the kernel drops the name the instant the process dies, crash included
#    — no stale socket to detect and clean up;
#  • nothing in /tmp shared between users, no path to derive.
# Second instance: bind fails with EADDRINUSE → connect, send "raise", exit.
# The first instance listens through a QSocketNotifier on the GUI event loop
# (app._RaiseSignalEmitter). Abstract names are per network namespace, which a
# desktop session shares.
NAME = f"\0nago-launcher-{os.getuid()}"

# The request, then the desktop's permission to come forward (see
# MainWindow._raise_window). The padding matters: a NAGO from before 25 Dec
# 2026 that is still open compares the first 16 bytes, stripped, to "raise".
ASK = b"raise".ljust(16)
OK = b"ok"


def claim() -> socket.socket:
    """Become the first instance and return the bound, listening socket. With
    another NAGO open, ask it to come forward and end this process."""
    asked = False
    for _attempt in range(5):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(NAME)
            srv.listen(4)
            return srv
        except OSError:
            srv.close()
        # Name taken — another NAGO is running. Ask it to come forward.
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(0.5)
                c.connect(NAME)
                c.sendall(ASK + os.environ.get("XDG_ACTIVATION_TOKEN", "").encode()[:400])
                asked = True
                if c.recv(2) == OK:
                    sys.exit(0)
        except TimeoutError:
            sys.exit(0)         # busy, e.g. still starting: it reads this later
        except OSError:
            pass
        # Closed without an answer: it was quitting. Take over.
        time.sleep(0.1)
    if asked:
        sys.exit(0)             # one from before 25 Dec 2026 never answers
    # Couldn't settle it (should not happen): run without the guard rather
    # than refuse to start.
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
