"""The menu shortcut: right paths, no terminal, nothing lost."""
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import add_to_menu  # noqa: E402


def fields(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


class MenuShortcutTests(unittest.TestCase):
    def test_points_at_this_folder_without_a_terminal(self):
        entry = fields(add_to_menu.desktop_entry("/usr/bin/python3", ROOT))
        self.assertEqual(shlex.split(entry["Exec"]), ["/usr/bin/python3", str(ROOT / "nago.py")])
        self.assertTrue(Path(entry["Icon"]).is_file())
        self.assertEqual(entry["Terminal"], "false")
        app = (ROOT / "nago_launcher/app.py").read_text()
        self.assertIn(f'setDesktopFileName("{entry["StartupWMClass"]}")', app)

    def test_awkward_folder_names_survive(self):
        folder = Path('/home/a b/100% "NAGO" $x `y` \\z')
        command = fields(add_to_menu.desktop_entry("/usr/bin/python3", folder))["Exec"]
        # Undo the file's own escaping and the field codes, as a menu does.
        command = command.replace("\\\\", "\\").replace("%%", "%")
        self.assertEqual(shlex.split(command.replace("\\`", "`").replace("\\$", "$")),
                         ["/usr/bin/python3", str(folder / "nago.py")])

    def test_existing_shortcut_is_kept_once_and_rerun_changes_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            target, backup = add_to_menu.install("mine", home)
            self.assertIsNone(backup)
            target, backup = add_to_menu.install("new", home)
            self.assertEqual((target.read_text(), backup.read_text()), ("new", "mine"))
            self.assertIsNone(add_to_menu.install("new", home)[1])
            self.assertEqual(backup.read_text(), "mine")

    def test_refuses_a_python_that_cannot_run_nago(self):
        with patch.object(add_to_menu, "_problem", return_value="No module named 'PyQt6'"):
            with self.assertRaises(SystemExit) as stop:
                add_to_menu.find_python()
        self.assertIn("No module named 'PyQt6'", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
