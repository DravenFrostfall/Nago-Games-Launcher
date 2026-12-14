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

- **Cold** starts with no NAGO thumbnails. **Warm** reuses the same home and thumbnail cache. The OS page cache is left alone. Plain libraries provide a control for run-to-run variation.
- Qt uses the offscreen platform at scale 1. The harness runs the launcher's Qt entry point, skipping single-instance IPC, terminal capture and Comet cleanup. The child receives isolated HOME and XDG directories, an empty executable search path and a Python socket connection guard.
- **First** and **repeat** refer to operations within one process, always in order of umu, Wine, Add, Edit and Settings. The Wine case follows umu and can benefit from shared caches. Use each runner's figures to compare revisions.

## Metrics

| Field | Boundary |
| --- | --- |
| frame_ms | From child launch, including Python and harness imports, to the first-frame callback |
| rebuild_ms | Synchronous library reload inside that callback, including database reads, card creation and filtering |
| ready_ms | Cumulative through deferred Settings page construction, including the 50 ms timer |
| settings_build_ms | Settings page construction alone, from NAGO's integer timing |
| settled_ms | Cumulative through Settings and thumbnail worker completion plus cache count verification |
| rss_mib | Resident memory from Linux procfs at that checkpoint |
| peak_mib | Process high-water RSS through the dialog and launch exercises |
| add, edit, settings | Construct and show the dialog synchronously. Settings reuses the startup page and includes revert, restyle and tab selection. Excludes later paints and background scans. |
| umu, wine | Synchronous preparation worker body and launch plan generation, including command and environment assembly. Synthetic executable and runner paths, no spawn, thread scheduling, HDR, Gamescope, Comet or user hooks. |

Startup milestones overlap. Do not add them. Thumbnail cache hits are synchronous during rebuild, while misses schedule background composition. Compare settled time as well as rebuild time. Memory includes Qt and the benchmark process. These numbers cannot predict time to the first game frame.

The JSON records raw samples, medians, median absolute deviations (MAD), ranges, platform, cgroup limits, Python and Qt versions, and a digest of the launcher Python sources. MAD is the median distance from the median. No performance threshold is enforced.
