# Phase 4 · Virtualized library prototype

**Keep the current renderer for players.** A reusable pool is worth pursuing for large libraries, but loading cached images on the UI thread during scrolling creates longer pauses. The prototype runs only inside [the benchmark](../benchmarks/grid.py). It adds no setting or alternative launch path.

## What changed in the experiment

The prototype keeps the full ordered game list and scroll height. It binds real GameCard widgets to visible rows plus one row above and below, reusing spare widgets when games leave the buffer. It uses NAGO's existing database, filters, card signals, grid geometry and painting. The app itself still creates every card. Its only structural changes extract card creation from the database read and reuse the existing reflow method after filtering.

## Results

Medians from three fresh process pairs per case, Qt 6.12.1 offscreen at 100%, 1082 × 708 viewport. Each cell shows **current → pooled**. All entries had playtime. Artwork used generated covers already in the thumbnail cache. See [raw samples](../benchmarks/phase4-grid.json).

| Metric | 50 plain | 1,000 plain | 250 cached covers |
|---|---:|---:|---:|
| Maximum cards observed including spares | 50 → 30 | 1,000 → 30 | 250 → 30 |
| Library rebuild, ms | 76 → 30 | 1,541 → 47 | 529 → 54 |
| App ready, ms | 887 → 569 | 2,247 → 888 | 1,064 → 555 |
| Resident memory at settling, MiB | 77 → 74 | 178 → 76 | 142 → 75 |
| Search, ms | 10 → 8 | 32 → 8 | 11 → 5 |
| Clear empty search, ms | 12 → 13 | 73 → 13 | 11 → 14 |
| Widen window, ms | 14 → 17 | 27 → 16 | 15 → 15 |
| Restyle, ms | 520 → 391 | 6,414 → 407 | 1,258 → 391 |
| Median scroll step, ms | 8.5 → 8.3 | 11.0 → 7.8 | 5.5 → 5.5 |
| 95th percentile scroll step, ms | 11.0 → 16.1 | 15.4 → 13.4 | 6.9 → 14.6 |
| Jump to bottom, ms | 9.7 → 14.4 | 15.8 → 20.9 | 4.7 → 22.9 |
| Return to top, ms | 9.4 → 21.7 | 10.3 → 17.6 | 6.1 → 21.8 |

A rebuild includes the database read and synchronous layout. App readiness includes interpreter startup and deferred Settings construction, so it is noisier. Memory includes the whole process. Restyling applies the light stylesheet and refreshes card accents. Each interaction includes two Qt event passes. Scroll steps move 48 pixels 40 times with hover suppressed. These are CPU-side elapsed times, not display frame times. Three pairs reveal large differences but cannot establish a precise crossover point.

## Checks and remaining work

The harness alternates which renderer runs first. It verifies visible IDs, titles, positions, cover presence, the pool bound and moving the first game to the end. Ten viewport captures per pair cover scrolling in both directions, search, empty results, resize, light theme and reordering. Cached-cover captures matched exactly. Placeholder glyphs differed by at most 2 levels per channel out of 255. An isolated test checks hover cleanup, rating, running state and play signal identity after reuse.

1. Prefetch nearby thumbnails off the UI thread with a bounded cache. Reject late results for a reused card or changed size. Repeat with detailed art, cold caches, rapid direction changes and real displays.
2. Make drag hit testing and gap placement use the full ordered IDs. The current drag code assumes every widget exists. Pin the source during auto-scroll and test cancellation, filtered lists and category ordering. The benchmark calls the reorder handler directly.
3. Exercise live animations, menus, focus, selection, editing, background updates, backup and prefix badges while scrolling. Verify state after leaving and returning to a game. The prototype assumes a static library with no running games.
4. Only consider rollout after scroll latency and interaction parity are verified. The 50-game case saved about 3 MiB and had slower jumps.
