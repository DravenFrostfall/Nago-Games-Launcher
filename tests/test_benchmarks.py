"""Check benchmark statistics without timing the test machine."""
import unittest

from benchmarks.report import render
from benchmarks.run import summarize


class BenchmarkTests(unittest.TestCase):
    def test_summary_handles_outliers_and_single_runs(self):
        samples = [{"ms": n} for n in (100, 4, 2, 1, 3)]
        self.assertEqual(summarize(samples)["ms"],
                         dict(median=3, mad=1, minimum=1, maximum=100))
        self.assertEqual(summarize(samples[:1])["ms"]["mad"], 0)

    def test_comparison_direction_and_zero_baseline(self):
        def data(name, value):
            result = dict.fromkeys(("python", "system", "cpu", "cpu_max", "memory_max",
                                    "qt", "pyqt", "pillow", "runs"), 1)
            result["cases"] = {name: {"summary": summarize([{"ms": value}])}}
            return result

        current = data("50-plain-cold", 3)
        self.assertIn("-25.0%", list(render(current, data("50-plain-cold", 4)))[-2])
        self.assertIn("n/a", list(render(current, data("50-plain-cold", 0)))[-2])
        with self.assertRaises(ValueError):
            list(render(current, data("50-plain-warm", 3)))
