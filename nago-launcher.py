#!/usr/bin/env python3
"""Kept so `python3 nago-launcher.py` still starts NAGO; same as nago.py.

The app's code now lives in the nago_launcher/ folder next to this file.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nago_launcher.app import main

main()
