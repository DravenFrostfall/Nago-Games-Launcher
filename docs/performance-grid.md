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

## Step 4 · Thumbnail loading and scrolling

The Library and Tools now request visible covers first, then two rows on each side.
Each page runs one batch of up to six images at a time. Scroll changes replace the
remaining queue. The in-memory image cache targets 32 MiB per grid and always
keeps enough space for the buffered rows at the current display scale. This
budget excludes widget, placeholder and Qt rendering costs. Cached PNG reads,
composition and startup cache cleanup run in the background. Shadow painting
checks the affected rows, with a full pass during drag.

Medians of three offscreen runs per version, 1082 × 708 viewport at 100%.
All games had playtime. The 250-cover fixture uses simple generated JPEGs and a
warm disk cache. The production renderer still creates a widget for each game.

| Production grid | Before | Step 4 |
|---|---:|---:|
| 250 covers, synchronous rebuild | 509 ms | 321 ms |
| App ready | 1,016 ms | 813 ms |
| Resident memory at settling | 143 MiB | 101 MiB |
| Median scroll step | 4.95 ms | 4.49 ms |
| 95th percentile step | 6.42 ms | 6.63 ms |
| Jump to bottom, two event passes | 4.85 ms | 7.55 ms |
| Additional wait for bottom artwork including buffer | 0 ms | 24.98 ms |
| Return to top | 5.26 ms | 5.57 ms |
| 1,000 plain games, median scroll step | 9.57 ms | 8.13 ms |
| 1,000 plain games, 95th percentile step | 11.85 ms | 12.69 ms |

Startup and memory show the clearest benefits. Slow scroll steps did not
consistently improve. A jump outside the memory cache can briefly show names
before covers arrive. The benchmark drains artwork between steps to verify
card contents, so it cannot measure sustained scrolling. The pooled prototype's
jump fell from 20.88 to 12.54 ms plus 21.63 ms for buffered artwork. Both
renderers produced matching settled captures with cached covers. Keep the pool
experimental. Test continuous scrolling, scrollbar jumps, high DPI and detailed
artwork on a real display.

## Step 5 — Continuous scrolling and fast jumps

The grid now fills its own background from the theme palette. This lets Qt
reuse existing pixels when scrolling and paint only the exposed area. A jump
cancels the remaining batch if none of its outstanding covers are still
wanted. After visible cards, the loader prioritizes the nearest rows in the
direction of travel. Both grids keep the same native-resolution artwork.

Run `python3 benchmarks/grid.py --scale 2 --runs 3 --sizes 50 --covers 250 --output /tmp/grid.json`.
The new burst sends 79 steps of 96 logical pixels down and back at up to
60 inputs per second. Events continue between steps without waiting for
artwork. Two jumps follow in consecutive turns. The existing settled checks
still compare both renderers.

Medians of three paired offscreen runs per revision with 250 cached
solid-color covers at 200% scale, alternating renderer order.

| Measurement | Shipping before | Shipping after | Pool before | Pool after |
| --- | ---: | ---: | ---: | ---: |
| 95th percentile burst input turn | 29.15 ms | 7.96 ms | 26.60 ms | 24.65 ms |
| Steps missing visible covers | 0 | 0 | 0 | 0 |
| Second jump until visible cards have artwork | 70.25 ms | 58.28 ms | 67.30 ms | 53.82 ms |

Input turns include two Qt event passes. Jump times end when the visible
cards have received their images. Both exclude compositor presentation.
Jump results overlap across runs. Allow for a brief delay after a jump.
The production grid remains faster during sustained scrolling. The pool
also lacks live drag support, so keep it experimental.

Separate offscreen checks with detailed synthetic art compared scrolled
pixels with a full repaint at seven offsets in both themes at 100%, 150%
and 200%. All 42 captures matched. Automated tests cover hover recovery,
drag order, double-click targeting, interrupted batches and reversal order.
Check real display pacing and mixed-scale monitor transitions on hardware.
