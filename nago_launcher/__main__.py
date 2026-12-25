"""`python3 -m nago_launcher` entry point."""
from .instance import claim

lock = claim()     # ends here when NAGO is already open

from .app import main  # noqa: E402  (loads everything, so only now)

main(lock)
