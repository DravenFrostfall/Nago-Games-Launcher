# Phase 4 performance audit

14 December 2026 UTC · develop · [26c9621](https://github.com/DravenFrostfall/Nago-Games-Launcher/commit/26c9621)

## Comparison with Phase 1

We repeated [the original benchmark](performance-baseline.md) in isolated profiles. The recorded CPU model, CPU and memory limits, OS, Python, PyQt, Qt and Pillow versions match. The measurements span all changes since Phase 1. Cloud scheduling, caches and the short sample series limit attribution to a particular change.

Times are milliseconds. Each row shows five samples per revision. The current ready time includes the median absolute deviation, a measure of spread. Ready measures through deferred Settings construction. The frame callback runs before loading cards. A cold profile has no NAGO thumbnails. Warm reuses the same profile in another process. Neither clears the OS cache.

| Library | Frame now | Rebuild before → now | Ready before | Ready now | Change | RSS before → now (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| 50 cold | 828 | 185 → 215 | 1,423 | 1,371 ± 118 | −4% | 86 → 85 |
| 50 warm | 381 | 166 → 172 | 928 | 779 ± 35 | −16% | 86 → 85 |
| 250 cold | 899 | 1,082 → 1,042 | 2,447 | 2,147 ± 229 | −12% | 151 → 150 |
| 250 warm | 407 | 967 → 1,011 | 1,797 | 1,665 ± 54 | −7% | 151 → 150 |
| 500 cold | 782 | 2,103 → 1,766 | 3,392 | 2,846 ± 170 | −16% | 233 → 232 |
| 500 warm | 384 | 1,943 → 1,759 | 2,767 | 2,472 ± 108 | −11% | 233 → 232 |
| 50 covers cold | 842 | 182 → 183 | 1,491 | 1,353 ± 33 | −9% | 97 → 96 |
| 50 covers warm | 352 | 232 → 179 | 1,055 | 795 ± 62 | −25% | 85 → 84 |

Readiness improved across all eight medians. Rebuilds were mixed. The 50-game cold rebuild took 30 ms longer, with a 29 ms median deviation and a range of 175–423 ms. Treat that as a result to recheck. The more consistent improvement was Settings construction, down 21–41% across cases. Resident memory barely changed.

## Dialogs and launch preparation

Warm profiles without artwork. First and repeat measure construction through synchronous show, excluding subsequent paints. Settings reuses the page built at startup.

| Games | Settings build | Open / repeat | Add / repeat | Edit / repeat | UMU / repeat | System Wine / repeat |
|---|---:|---:|---:|---:|---:|---:|
| 50 | 194 | 73 / 62 | 127 / 116 | 327 / 312 | 1.01 / 0.66 | 0.35 / 0.26 |
| 250 | 213 | 67 / 69 | 133 / 111 | 323 / 353 | 0.81 / 0.70 | 0.30 / 0.36 |
| 500 | 206 | 71 / 68 | 119 / 119 | 321 / 342 | 0.68 / 0.61 | 0.32 / 0.27 |

At 500 games Phase 1 took 295 ms to build Settings, 166 ms to open Add and 370 ms to open Edit. Reopening Edit barely changed from 346 to 342 ms. Profile construction and styling before caching any game-specific widgets.

The launch benchmark runs the preparation worker body synchronously and builds a command and environment for a synthetic executable. It never executes a runner. Wine follows UMU and can reuse caches. These results exclude thread startup, user hooks, display probes, real prefix contents, runtime updates, process creation and the game window. On hardware, compare the same title, prefix and runner across first and repeat launches using NAGO's preparation and spawn logs. Record update status and display options.

## Large libraries and artwork

Three pairs per row below, with the same settings. The 250 and 500 plain controls and 50 covers appear above. RSS is resident memory after thumbnail completion. Peak includes subsequent dialog exercises. Columns are independent medians of overlapping milestones.

| Library | Frame | Rebuild | Ready | Settled | RSS / peak (MiB) |
|---|---:|---:|---:|---:|---:|
| 1,000 plain cold | 830 | 3,889 | 5,055 | 5,084 | 396 / 413 |
| 1,000 plain warm | 391 | 3,499 | 4,223 | 4,248 | 396 / 412 |
| 250 covers cold | 781 | 860 | 1,975 | 3,286 | 200 / 205 |
| 250 covers warm | 354 | 976 | 1,623 | 1,634 | 147 / 168 |
| 500 covers cold | 951 | 2,066 | 3,344 | 6,449 | 334 / 336 |
| 500 covers warm | 393 | 1,933 | 2,609 | 2,618 | 227 / 248 |
| 1,000 covers cold | 812 | 4,334 | 5,649 | 11,863 | 596 / 599 |
| 1,000 covers warm | 448 | 4,496 | 5,314 | 5,337 | 385 / 405 |

At 1,000 covers, warm readiness ranged from 4.65 to 6.63 seconds. Cached PNGs load synchronously during rebuild. On a miss, the [thumbnail worker](../nago_launcher/art_workers.py) decodes and scales images in the background, then sends them to the UI. Cold completion at 11.86 seconds includes work after the window becomes usable. The extra 211 MiB of cold RSS warrants checking worker allocations and image lifetimes. One snapshot cannot establish a leak. Fixtures are solid-color JPEGs on local storage. Real images, drive speeds and display scaling can change the cost.

## Where the library spends time

One separate instrumented cold run per plain size. The 1,082 × 708 viewport intersected 15 cards in every case. The widget count covers the whole application. The timer count covers the Library page and includes inactive timers. Next turn measures the delay from the first-frame callback until a queued timer can run after reload. It is a proxy for responsiveness, with no physical input or compositor timing.

| Games | Card factory | First filter and position | Reload | Next turn | Widgets | Timers | Idle RSS (MiB) | Idle CPU (% of one core) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 50 | 134 | 43 | 180 | 186 | 725 | 153 | 85 | 0.12 |
| 250 | 1,106 | 234 | 1,350 | 1,368 | 2,325 | 753 | 151 | 0.025 |
| 500 | 1,505 | 490 | 2,016 | 2,056 | 4,325 | 1,503 | 232 | 0.015 |
| 1,000 | 3,341 | 1,145 | 4,524 | 4,595 | 8,325 | 3,003 | 396 | 0.050 |

The [library](../nago_launcher/library_page.py) constructs every [card](../nago_launcher/cards.py), then parents, positions and shows matching widgets through [reflow](../nago_launcher/library_grid.py). The two measured stages accounted for 4,486 of 4,524 ms in the largest run. This leaves 38 ms for everything else in reload, including the database reads. Widget counts increased by eight per additional game.

### Interaction costs

Medians of five operations in each process, in milliseconds. Search narrows to ten entries. Category filters and reverse-sorts half the library. Reorder includes persisting a drag to the end. Resize includes the synchronous resize handler. Only the scroll jump includes an additional event-processing pass. Continuous scrolling and actual frame rates need desktop testing.

| Games | Search | Clear | Category | Reorder | Resize | Scroll jump |
|---|---:|---:|---:|---:|---:|---:|
| 50 | 1.39 | 1.68 | 3.26 | 3.38 | 1.30 | 9.25 |
| 250 | 6.04 | 6.54 | 9.52 | 6.87 | 3.40 | 9.94 |
| 500 | 11.05 | 14.48 | 17.47 | 12.38 | 5.43 | 10.65 |
| 1,000 | 24.92 | 28.51 | 37.39 | 19.12 | 7.54 | 11.18 |

The search box also waits 150 ms after typing. Filtering hides all cards before showing matches, including unchanged ones. The full-grid work alone exceeds a 16.7 ms frame budget at 1,000 games. Recheck after improving card creation.

### Idle work and dialog lifetime

Each five-second idle sample started after a 3.2-second settling period. Each process had two OS threads and zero active repeating QTimers among the window's descendants at the snapshot. Session polling runs every two seconds during play and stops when sessions end. The [main window](../nago_launcher/main_window.py) schedules thumbnail pruning on a worker and a delayed prefix refresh. [Prefix enumeration](../nago_launcher/launch.py) still checks paths synchronously before background size measurement. Empty profiles with no configured external prefixes or Steam credentials cannot expose stalls on disconnected drives or network sync.

With 50 games, ten cycles of opening and cancelling Add, Edit and Settings left zero game or settings dialogs and exactly 725 widgets after every cycle. RSS went from 89.96 MiB to 91.64 after one cycle, 91.89 after three and 91.98 after ten. This short test found no accumulating dialog widgets. It cannot rule out longer-term memory growth or leaks in other workflows.

## Recommended order

1. **Prioritize the first usable library view.** Prototype creating just the visible rows and a buffer. Compare time to first usable cards, total work and RSS against this report. Test keyboard navigation, animations, drag targets, hover, filtering and live session changes before adopting it.
2. **Prioritize artwork in view.** Measure how much cached decoding can move off the UI thread, cap pending work and verify stale images cannot land on recycled cards. Track cold peak memory separately.
3. **Profile Edit and deferred Settings.** Repeated Edit creation still costs about a third of a second. Check which sections can safely wait until opened, preserving unsaved state and signals.
4. **Recheck search and category changes** after the grid prototype. Minimize redundant hide, show and move operations. Keep drag order and hidden entries intact.
5. **Leave idle polling and runner rules alone for now.** Test physical displays, mounted prefixes, real game startup and a longer session before changing these paths.

[Reproduction guide](../benchmarks/README.md) · [Matched samples](../benchmarks/phase4.json) · [Large library samples](../benchmarks/phase4-large.json) · [Interaction samples](../benchmarks/phase4-interactions.json)

### Step 6 — Idle CPU and memory

Run `python3 benchmarks/audit.py --sizes 1000 50 --output /tmp/idle.json`.
One offscreen run per revision used empty profiles with synthetic games,
no cover art and no real game process. Measurements compare the Step 5
grid with and without deferred hover controls and badge visibility handling.

| Measurement | Before | After |
| --- | ---: | ---: |
| 1,000 games, idle RSS | 146.04 MiB | 114.39 MiB |
| 1,000 games, application widgets | 4,308 | 2,308 |
| 1,000 games, library QTimers including inactive ones | 2,004 | 4 |
| 50 games, idle RSS | 76.28 MiB | 74.71 MiB |
| 1,000 games, CPU time in five idle seconds | 3.48 ms | 7.73 ms |
| 1,000 games, hidden prefix badge ticks in five seconds | 314 | 0 |
| 1,000 games, CPU time with that hidden badge | 55.51 ms | 12.03 ms |

Ordinary idle CPU stayed below 0.2% of one core in these short samples.
There were no repeating window timers active at rest. The hidden-window
test starts the Run File in Prefix indicator without launching a process.
It checks that the indicator resumes when shown. Session polling, controller
monitoring and backup timing are unchanged.

Each card now creates its overlay, rating row, animation and two timers on
first interaction and reuses them. Memory savings depend on how many cards
have been touched since the grid was built. After ten Add, Edit and Settings
cycles in the 50-game case, the widget count held at 409 with zero retained
dialogs. RSS went from 88.82 MiB to 90.53 MiB by cycle five and was unchanged
at cycle ten. Check longer gaming sessions and tray behavior on hardware.
