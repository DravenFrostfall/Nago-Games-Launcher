"""What a Proton build supports, read from the build itself.

No list of build names or versions to keep up to date: a switch counts as
supported when the build contains the variable NAGO sends for it. Every answer
is None when NAGO can't tell (an auto choice nothing is installed for yet,
System Wine, an unreadable folder). Leave the switch alone then.
"""

from pathlib import Path

_CACHE: dict = {}      # (file, mtime, names) -> bool


def _contains(path: Path, names: tuple) -> "bool | None":
    """Whether the file mentions any of these variable names."""
    try:
        key = (str(path), path.stat().st_mtime_ns, names)
        if key not in _CACHE:
            data = path.read_bytes()
            _CACHE[key] = any(name.encode() in data for name in names)
    except (OSError, ValueError):
        return None
    return _CACHE[key]


def _folder(proton: str) -> Path:
    # The Proton picker stores the `proton` script itself ('.../GE-Proton10-15/
    # proton'), a hand-typed PROTONPATH is usually the folder. Take either.
    path = Path(proton or "")
    return path.parent if path.name == "proton" and not path.is_dir() else path


def script_reads(proton: str, name: str) -> "bool | None":
    """Whether the build's own launch script reads this variable."""
    return _contains(_folder(proton) / "proton", (name,))


def reads_sdl(proton: str) -> "bool | None":
    """GE-Proton and Proton-CachyOS do, Valve's Proton doesn't."""
    return script_reads(proton, "PROTON_USE_SDL")


def legacy_dx_by_default(proton: str) -> "bool | None":
    """GE-Proton 11-14+ runs Direct3D 3 to 8 through Vulkan unless told not
    to. A build that can be told not to is one that does it by default."""
    return script_reads(proton, "PROTON_NO_D7VK")


def reads_gstreamer(proton: str) -> "bool | None":
    """Whether Force GStreamer does anything. Wine reads that variable, not
    the launch script, in the DLL that opens video files. Proton-CachyOS and
    GE-Proton 10 have it. GE-Proton 11 dropped GStreamer, Valve never had the
    switch."""
    names = ("PROTON_MEDIA_FORCE_GST", "PROTON_MEDIA_USE_GST")
    for lib in ("lib", "lib64"):      # lib64: Proton 9 and older
        found = _contains(_folder(proton) / "files" / lib / "wine" / "x86_64-windows"
                          / "mfsrcsnk.dll", names)
        if found is not None:
            return found
    return None
