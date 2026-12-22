#!/usr/bin/env python3
"""Add NAGO to your application menu:   python3 add_to_menu.py

Writes the shortcut with the right paths for this folder and this Python.
Run it again if you move the folder. No sudo needed.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Must match app.setDesktopFileName() in nago_launcher/app.py, or the taskbar
# shows a blank icon and the bouncing cursor never stops.
NAME = "nago-launcher"

_CHECK = ("import sys; assert sys.version_info >= (3, 10), 'Python 3.10 or newer is needed';"
          " import PyQt6.QtWidgets, requests, PIL")


def _problem(python: str) -> str:
    """Why this Python can't run NAGO, or an empty string if it can. Checked
    here because a menu shortcut has no terminal to show the error in."""
    try:
        run = subprocess.run([python, "-c", _CHECK], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if run.returncode == 0:
        return ""
    return (run.stderr.strip().splitlines() or ["it did not start"])[-1]


def find_python() -> str:
    """NAGO's own virtual environment if there is one, else the Python
    running this script."""
    problems = []
    for python in (HERE / ".venv" / "bin" / "python", Path(sys.executable)):
        # Not resolved: a virtual environment's python is a link to the system
        # one, and following it would lose the installed packages.
        if not python.exists():
            continue
        why = _problem(str(python))
        if not why:
            return str(python)
        problems.append(f"  {python}\n    {why}")
    sys.exit("NAGO can't run yet, so no shortcut was made:\n" + "\n".join(problems)
             + "\n\nInstall its Python packages first (see Requirements in README.md).")


def _quoted(arg: str) -> str:
    """One Exec argument. The desktop entry format escapes twice: once inside
    the quotes, once for the file itself. A % would start a field code."""
    for char in '\\"`$':
        arg = arg.replace(char, "\\" + char)
    return '"' + arg.replace("\\", "\\\\").replace("%", "%%") + '"'


def desktop_entry(python: str, folder: Path) -> str:
    icon = str(folder / "assets" / "icons" / "nago-logo.png").replace("\\", "\\\\")
    return f"""[Desktop Entry]
Type=Application
Name=NAGO Launcher
Comment=Launch your Linux, Proton, GOG and Steam games
Exec={_quoted(python)} {_quoted(str(folder / "nago.py"))}
Icon={icon}
Categories=Game;
Terminal=false
StartupNotify=true
StartupWMClass={NAME}
"""


def install(text: str, data_home: Path) -> tuple[Path, Path | None]:
    """Write the shortcut. A different one already there is kept as .bak,
    which menus ignore. Returns the shortcut and the copy, if any."""
    target = data_home / "applications" / f"{NAME}.desktop"
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists() and target.read_bytes() != text.encode():
        backup = target.with_name(target.name + ".bak")
        shutil.copy2(target, backup)
    target.write_text(text, encoding="utf-8")
    return target, backup


def main() -> None:
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    target, backup = install(desktop_entry(find_python(), HERE), data_home)
    refresh = shutil.which("update-desktop-database")
    if refresh:
        subprocess.run([refresh, "-q", str(target.parent)], check=False)
    print("NAGO is in your application menu.")
    print(f"Shortcut: {target}")
    if backup:
        print(f"Your old shortcut was kept as: {backup}")


if __name__ == "__main__":
    main()
