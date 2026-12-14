"""Render one benchmark as Markdown or compare two matching reports."""
import argparse
import json
from pathlib import Path
import sys


def render(data, baseline=None):
    if baseline:
        for key in ("python", "system", "cpu", "cpu_max", "memory_max", "qt", "pyqt", "pillow", "runs"):
            if data[key] != baseline[key]:
                print(f"Warning: {key} differs between runs", file=sys.stderr)
        if data["cases"].keys() != baseline["cases"].keys():
            raise ValueError("Compare the same library sizes and cover counts")
    for case, results in data["cases"].items():
        yield f"### {case}\n"
        extra = " Baseline | Change |" if baseline else ""
        yield "| Metric | Median | MAD | Range |" + extra
        yield "| --- | ---: | ---: | ---: |" + (" ---: | ---: |" if baseline else "")
        for key, stats in results["summary"].items():
            m = stats["median"]
            line = (f"| {key} | {m:.3f} | {stats['mad']:.3f} | "
                    f"{stats['minimum']:.3f}–{stats['maximum']:.3f} |")
            if baseline:
                old = baseline["cases"][case]["summary"][key]["median"]
                delta = f"{100 * (m / old - 1):+.1f}%" if old else "n/a"
                line += f" {old:.3f} | {delta} |"
            yield line
        yield ""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    old = json.loads(args.baseline.read_text()) if args.baseline else None
    print("\n".join(render(json.loads(args.result.read_text()), old)))
