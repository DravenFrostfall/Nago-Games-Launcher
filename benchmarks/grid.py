"""Compare the shipping library and a bounded GameCard pool in fresh processes."""
import argparse
import json
from pathlib import Path
from statistics import median

from run import pair


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--sizes", nargs="+", type=int, default=[50, 1000])
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--covers", type=int, default=250)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 0 < args.scale < float("inf"):
        parser.error("Use a positive finite scale")
    cases = [(n, False) for n in args.sizes]
    if args.covers:
        cases.append((args.covers, True))
    if args.runs < 1 or min(n for n, _ in cases) < 50:
        parser.error("Use positive runs and at least 50 games")
    results = []
    order = ["grid-full", "grid-pool"]
    for count, artwork in cases:
        for i in range(args.runs):
            data = dict(pair(count, artwork, played=True, grid_order=order, scale=args.scale))
            full, pool = [data[k]["metrics"] for k in ("grid-full", "grid-pool")]
            results.append(dict(scale=args.scale, games=count, artwork=artwork, qt=data["grid-full"]["qt"],
                                full=full, pool=pool))
            args.output.write_text(json.dumps(results, indent=2) + "\n")
            order.reverse()
        print(count, "cached" if artwork else "plain", flush=True)
        for key in ("rebuild_ms", "ready_ms", "rss_mib", "max_cards", "step_ms", "step_p95_ms",
                    "jump_ms", "bottom_art_wait_ms", "back_ms", "return_art_wait_ms", "search_ms", "clear_ms", "resize_ms", "theme_ms", "end_mib",
                    "burst_p95_ms", "incomplete_steps", "jump_visible_ms"):
            print(key, *(round(median(r[mode][key] for r in results[-args.runs:]), 2)
                         for mode in ("full", "pool")), flush=True)


if __name__ == "__main__":
    main()
