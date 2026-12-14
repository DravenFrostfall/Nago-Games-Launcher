# Phase 4 startup and initial library loading

14 December 2026 UTC · develop · compared with the [Step 1 audit](performance-phase4.md)

## Changes

[LibraryPage](../nago_launcher/library_page.py) creates cards directly in the grid. This removes a separate reparenting pass. [GameCard](../nago_launcher/cards.py) renders missing artwork on first paint. If the cover arrives first, the placeholder is never allocated. A change to the accent or removal of artwork invalidates the placeholder. The next paint uses the current theme and initials or tool glyph.

The card creates the running label, backup label, prefix spinner and playtime badge only when each is needed. It reuses them afterward. Existing hover and rating controls are still present. All games still have their own card, and the same startup callback builds Settings and schedules background work.

## Startup results

Three cold/warm pairs per case, 36 starts in total. The original measurements used five pairs for 50, 250 and 500 plain games and 50 covers, and three pairs for 1,000 games. Times are medians in milliseconds. Spread is median absolute deviation. The ready checkpoint includes deferred Settings construction. Measurements use generated games and offscreen Qt at scale 1. Treat small changes as directional.

| Warm library | Rebuild before → after | Ready before → after | Ready change | RSS before → after (MiB) |
|---|---:|---:|---:|---:|
| 50 plain | 172 → 55 | 779 → 656 ± 30 | −16% | 85 → 75 |
| 250 plain | 1,011 → 246 | 1,665 → 836 ± 35 | −50% | 150 → 89 |
| 500 plain | 1,759 → 468 | 2,472 → 1,059 ± 5 | −57% | 232 → 107 |
| 1,000 plain | 3,499 → 1,149 | 4,223 → 1,794 ± 78 | −58% | 396 → 143 |
| 50 covers | 179 → 78 | 795 → 688 ± 54 | −13% | 84 → 81 |
| 1,000 covers | 4,496 → 1,843 | 5,314 → 2,529 ± 35 | −52% | 385 → 327 |

Cold readiness at 1,000 games fell from 5.06 to 2.16 seconds without artwork and from 5.65 to 2.56 seconds with covers. Finishing all 1,000 thumbnails still took 9.18 seconds from launch, down from 11.86. Initial frame timing moved much less than rebuild time. Cold frames ranged from 788 to 854 ms across case medians.

RSS is sampled after thumbnail completion and before scrolling. Missing artwork is drawn and retained when a card is first seen. The 143 MiB startup measurement is not a bound on memory after browsing all games. Cached covers still load on the UI thread.

## Libraries with saved playtime

The standard fixtures have zero playtime. A separate 12-start comparison gave every game in a 250-game plain library a visible playtime badge. Across three pairs per revision, warm rebuild fell from 872 to 436 ms, readiness from 1,480 to 1,023 ms and RSS from 156 to 98 MiB. Cold readiness fell from 2,169 to 1,579 ms. See [before](../benchmarks/phase4-played-before.json) and [after](../benchmarks/phase4-played-after.json) samples.

## First use and interaction costs

In a separate 1,000-game diagnostic run, card construction took 886 ms, down from 3,341 ms. First filtering and positioning took 473 ms, down from 1,145 ms. The next Qt event-loop turn after the first-frame callback arrived at 1.46 seconds instead of 4.60. The same 15 cards intersected the viewport. The application had 4,325 widgets versus 8,325, and the Library owned 2,003 timers versus 3,003. No active repeating timers appeared in either idle snapshot.

The first jump to the bottom took 28.2 ms versus 11.2 ms in the original run. Median jump time across five attempts was 11.9 versus 11.2 ms. This single first jump suggests a possible hitch when a large group of unseen placeholders needs painting at once. Check first visits and continuous scrolling on a physical display. In the next prototype, consider preparing a small buffer of cards beyond the viewport and compare against this implementation.

Four regression cases cover hidden cards, cached artwork, clearing a cover, badge transitions, and changes to playtime during a session. All 148 tests passed at scales 1 and 1.5. Offscreen pixel checks matched the previous implementation in 56 comparisons across both scales and themes, including Library, Tools, running and backup labels, prefix activity, artwork and accent changes.

[Reproduction guide](../benchmarks/README.md) · [Startup samples](../benchmarks/phase4-startup.json) · [Interaction samples](../benchmarks/phase4-startup-interactions.json)
