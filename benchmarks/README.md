# NAGO performance benchmarks

Run from the repository root on Linux with the launcher dependencies installed. Close other CPU-heavy apps and use the same machine, power mode and Python environment on both revisions.

```sh
python3 benchmarks/run.py --output /tmp/nago-before.json
# After the change
python3 benchmarks/run.py --output /tmp/nago-after.json
python3 benchmarks/report.py /tmp/nago-after.json --baseline /tmp/nago-before.json
```

For a quick functional check use `--runs 1 --sizes 3 --covers 3`. For a longer run use `--runs 10`. Pass `--covers 0` to skip artwork. Redirect the report to a Markdown file for easy reading. Omit `--baseline` for one run. Positive percentages mean more time or memory. Compare medians alongside the spread and repeat noisy results before drawing conclusions.

## Workload

The default run measures five independent pairs per case. Plain libraries contain 50, 250 and 500 games. A separate 50-game case has one generated solid-color 600 × 900 JPEG per game. These are inexpensive to decode compared with detailed art. Each pair starts from a newly seeded SQLite library and temporary home. Fixture creation is outside the timings. Both starts use fresh Python processes.

- **Cold** starts with no NAGO thumbnails. **Warm** reuses the same home. The harness primes the remaining offscreen covers after saving the cold measurements. The OS page cache is left alone. Plain libraries provide a control for run-to-run variation.
- Qt uses the offscreen platform at scale 1. The harness runs the launcher's Qt entry point, skipping single-instance IPC, terminal capture and Comet cleanup. The child receives isolated HOME and XDG directories, an empty executable search path and a Python socket connection guard.
- **First** and **repeat** refer to operations within one process, always in order of umu, Wine, Add, Edit and Settings. The Wine case follows umu and can benefit from shared caches. Use each runner's figures to compare revisions.

## Metrics

| Field | Boundary |
| --- | --- |
| frame_ms | From child launch, including Python and harness imports, to the first-frame callback |
| rebuild_ms | Synchronous library reload inside that callback, including database reads, card creation and filtering |
| ready_ms | Cumulative through deferred Settings page construction, including the 50 ms timer |
| settings_build_ms | Settings page construction alone, from NAGO's integer timing |
| settled_ms | Cumulative through Settings and completion of the initial buffered rows and artwork verification |
| rss_mib | Resident memory from Linux procfs at that checkpoint |
| peak_mib | Process high-water RSS through the dialog and launch exercises |
| add, edit, settings | Construct and show the dialog synchronously. Settings reuses the startup page and includes revert, restyle and tab selection. Excludes later paints and background scans. |
| umu, wine | Synchronous preparation worker body and launch plan generation, including command and environment assembly. Synthetic executable and runner paths, no spawn, thread scheduling, HDR, Gamescope, Comet or user hooks. |

Startup milestones overlap. Do not add them. Both thumbnail reads and composition now run in the background. Older cold settled times included every cover. Compare settled time as well as rebuild time. Memory includes Qt and the benchmark process. These numbers cannot predict time to the first game frame.

The JSON records raw samples, medians, median absolute deviations (MAD), ranges, platform, cgroup limits, Python and Qt versions, and a digest of the launcher Python sources. MAD is the median distance from the median. No performance threshold is enforced.

## Phase 4 workloads

Run these sequentially so the measurements do not compete for CPU or disk.

```sh
python3 benchmarks/run.py --output /tmp/phase4.json
python3 benchmarks/report.py /tmp/phase4.json --baseline benchmarks/baseline.json
python3 benchmarks/run.py --sizes 1000 --covers 250 500 1000 --runs 3 --output /tmp/phase4-large.json
python3 benchmarks/audit.py --output /tmp/phase4-interactions.json
```

The last command uses one fresh, plain library per size. Each run uses the same isolated child setup as the startup benchmark. These are diagnostic samples, separate from the uninstrumented startup results.

- `cards_ms` sums time in the card factory. `initial_filter_ms` includes the first positioning and visibility pass. Both are part of `reload_ms`. `next_turn_ms` runs from the first-frame callback to a queued zero-delay timer. It approximates how long Qt waits to service new events, excluding later stalls such as Settings construction.
- After 3.2 seconds to allow deferred startup work, the child samples process CPU over five seconds of the Qt event loop. Divide CPU time by wall time and multiply by 100 for percent of one logical CPU. Timers list active repeating QTimers owned by the main window and descendants. The library timer count includes dormant timers. Thread counts include Qt and system threads.
- Five iterations narrow the list to ten games, clear it, display a half-library category in reverse order, move the first game to the end and widen the window by 240 pixels. Durations measure synchronous work. The search field's 150 ms debounce is excluded. The scrollbar jump from top to bottom additionally processes pending events once. It does not measure continuous scroll smoothness.
- At 50 games, ten cycles invoke the real Add, Edit and Settings slots and cancel each modal on the next event-loop turn. The harness lets Qt process deferred deletion and runs Python garbage collection before counting widgets and sampling resident memory. Allocator caches can keep memory resident after objects are released.

## Phase 4 startup follow-up

Repeat on both revisions with the same harness. The first command exercises plain libraries and both extremes of artwork count. The second isolates the cost of showing a nonzero playtime badge on every card. It seeds 79 minutes times each game ID. Its case names end in `-played` to prevent accidental comparisons with empty playtime.

```sh
python3 benchmarks/run.py --sizes 50 250 500 1000 --covers 50 1000 --runs 3 --output /tmp/startup.json
python3 benchmarks/run.py --played --sizes 250 --covers 0 --runs 3 --output /tmp/played.json
python3 benchmarks/audit.py --sizes 50 1000 --output /tmp/startup-interactions.json
```

The [startup follow-up](../docs/performance-startup.md) compares matching cases from the two Step 1 datasets. RSS is sampled before scrolling. Cards without artwork retain their placeholder after first paint, so scrolling through the full library can increase memory use.

## Virtualized grid comparison

Run `python3 benchmarks/grid.py --runs 3 --output /tmp/nago-grid.json` from the repository root. The default cases are 50 and 1,000 plain games and 250 with cached artwork. Override with `--sizes 100 500 --covers 1000` or skip covers with `--covers 0`. The two printed columns are current and pooled. The jump and return timings cover two event passes. The separate art waits measure additional time to finish the buffered rows before checking the image. Each pair uses a disposable home and separate processes. Artwork cases populate the cache with an extra cold run outside the comparison. See [method, results and limitations](../docs/performance-grid.md).
