#!/usr/bin/env python3
"""Start NAGO Launcher:   python3 nago.py

The app's code lives in the nago_launcher/ folder next to this file
(one module per area: game_dialog.py, library_page.py, theme.py, ...).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nago_launcher.instance import claim

lock = claim()     # ends here when NAGO is already open

from nago_launcher.app import main  # noqa: E402  (loads everything, so only now)

main(lock)
