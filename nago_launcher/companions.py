"""User-owned native applications. Only shortcuts belong to library entries."""
import os
from pathlib import Path
import shutil
import tempfile

from PyQt6.QtCore import QProcess

from .common import NAGO_HOME


def storage():
    return NAGO_HOME / "companions"


def managed(path):
    return Path(path).resolve().is_relative_to(storage().resolve())


def app_folder(path):
    entry = Path(path)
    if managed(entry):
        parts = entry.resolve().relative_to(storage().resolve()).parts
        if len(parts) > 1:
            return storage() / parts[0]
    return entry.parent


def command(path):
    """Validate without launching. Let executable scripts choose their interpreter."""
    entry = Path(path)
    if not entry.is_absolute() or not entry.is_file():
        raise ValueError(f"Companion app unavailable. Check its location in Edit Game.\n{entry}")
    with entry.open("rb") as stream:
        header = stream.read(4)
    if header.startswith(b"MZ") or entry.suffix.lower() in (".exe", ".bat", ".cmd"):
        raise ValueError("Choose a Linux app. Add Windows programs as Utilities instead.")
    if os.access(entry, os.X_OK) and header.startswith((b"#!", b"\x7fELF")):
        return [str(entry)]
    interpreter = {".sh": "bash", ".py": "python3"}.get(entry.suffix.lower())
    if not interpreter:
        raise ValueError("Choose a .sh or .py script, or a Linux app with execute permission.")
    return [interpreter, str(entry)]


def launch(path):
    args = command(path)
    process = QProcess()
    process.setProgram(args[0])
    process.setArguments(args[1:])
    process.setWorkingDirectory(str(Path(path).parent))
    process.setStandardInputFile(QProcess.nullDevice())
    process.setStandardOutputFile(QProcess.nullDevice())
    process.setStandardErrorFile(QProcess.nullDevice())
    started, _ = process.startDetached()
    if not started:
        raise OSError(f"Could not start the companion. Check its permissions and interpreter.\n{path}")


def import_paths(folder, path):
    """Return the chosen root and relative entry, never infer a folder to copy."""
    source = Path(folder).resolve(strict=True)
    entry = Path(os.path.abspath(path))
    root = storage().resolve()
    if (not source.is_dir() or source == Path.home().resolve() or source.parent == source
            or root.is_relative_to(source) or source.is_relative_to(root)):
        raise ValueError("Select just the companion application's own folder.")
    if not entry.resolve(strict=True).is_relative_to(source) or not entry.is_relative_to(source):
        raise ValueError("Choose a startup file inside the selected application folder.")
    command(entry)
    return source, entry.relative_to(source)


def import_app(folder, path):
    """Publish a complete folder atomically, never replacing an existing app."""
    from .prefix_install import _move
    source, relative = import_paths(folder, path)
    root = storage()
    if root.is_symlink():
        raise ValueError("The companions folder is a symbolic link. Use Link instead.")
    root.mkdir(parents=True, exist_ok=True)

    links = []

    def check_links(directory, names):
        for name in names:
            item = Path(directory) / name
            if item.is_symlink():
                links.append(item.relative_to(source))
                # Absolute links would still point at the old installation.
                if os.path.isabs(os.readlink(item)) or not item.resolve().is_relative_to(source):
                    raise ValueError(f"Use Link for apps with external or absolute links.\n{item}")
        return []

    with tempfile.TemporaryDirectory(dir=NAGO_HOME, prefix=".import-") as tmp:
        staged = Path(tmp) / "app"
        shutil.copytree(source, staged, symlinks=True, ignore=check_links)
        # A link through ../<original folder> may escape when the copy is renamed.
        for link in links:
            if not (staged / link).resolve().is_relative_to(staged.resolve()):
                raise ValueError(f"Use Link for apps with links outside the copied folder.\n{link}")
        command(staged / relative)
        for number in range(1, 10001):
            target = root / (source.name if number == 1 else f"{source.name} ({number})")
            try:
                _move(staged, target)
            except FileExistsError:
                continue
            return str(target / relative)
    raise OSError("No available companion folder name.")
