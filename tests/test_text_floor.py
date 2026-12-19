"""No tiny text: every literal font size in NAGO's code and stylesheet is
at least MIN_TEXT_PX (the owner's rule, see AGENTS.md). Computed sizes must
clamp to MIN_TEXT_PX themselves."""
import re
import unittest
from pathlib import Path

from nago_launcher.common import MIN_TEXT_PX

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = (
    re.compile(r"font-size:\s*(\d+(?:\.\d+)?)px"),
    re.compile(r"font-size:\s*(\d+(?:\.\d+)?)pt"),
    re.compile(r"setPixelSize\((\d+)\)"),
    re.compile(r"setPointSize(?:F)?\((\d+(?:\.\d+)?)\)"),
    re.compile(r"_(?:label|desc)_px\s*(?:,\s*\w+\._\w+_px)?\s*=\s*(\d+)"),
)


class TextFloor(unittest.TestCase):
    def test_no_literal_text_size_below_the_floor(self):
        files = sorted((ROOT / "nago_launcher").rglob("*.py")) + [ROOT / "assets" / "nago-launcher.qss"]
        bad = []
        for f in files:
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                for pat in PATTERNS:
                    for m in pat.finditer(line):
                        size = float(m.group(1))
                        # pt sizes: 13px is ~9.75pt; compare in px.
                        px = size * 4 / 3 if pat.pattern.endswith("pt") else size
                        if px < MIN_TEXT_PX:
                            bad.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
        self.assertEqual(bad, [], "text below MIN_TEXT_PX:\n" + "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
