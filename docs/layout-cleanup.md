# Phase 2 layout cleanup

Compared with develop at cb1c73e. The current Settings dialog now owns a single three-page layout. Its persistent page is reused when the dialog reopens.

## Controls and state

| Area | Source and defaults | Events and dependencies |
| --- | --- | --- |
| General | Dark theme, default accent, 180 px cards, play button, ratings, smooth scrolling and hover details on | Exclusive Light and Dark buttons supply the theme directly. Revert cancels the accent timer. Slider changes update the size label. |
| Tray | Hide on launch and close to tray off, restore on exit on | Hide on launch enables the restore control. Disabling it retains the preference. |
| Accounts | Empty SteamGridDB key and Comet name by default | Show toggles key masking. The separate Steam API key has no editor and stays untouched during merge-save. Comet availability gates GOG sign-in. Leaving Tools disarms clipboard monitoring. |
| Wine and Proton | Saved runner or GE-Proton fallback, default prefix path, shader cache off, automatic scaling | Rescan stays in the selector. Browse and Save use the same path field. The global environment grid keeps row order and values containing equals signs. |
| Tools | NAGO manages OptiScaler by default. NW.js starts unset. | Each installer retains its handler and status. Browse updates the pending NW.js path, tooltip and status. Cancel restores the saved path. |
| Add and Edit | Add defaults to Proton. Edit loads the stored runner and fresh playtime. | The Steam generator is created on first Steam selection and retained on later switches. Only Edit builds playtime controls. Save still uses the staged playtime only when changed. |

Some controls remain under a hidden parent in the game dialogs. They hold values for inactive modes and prevent controls from becoming separate windows when a signal changes their visibility. They no longer need a hidden layout or a recursive search to detach each widget.

## Before and after

Qt descendants and median warm construction times at 100% scale. Times in milliseconds, with median absolute deviation.

| Surface | Widgets | Layouts | Before | After |
| --- | ---: | ---: | ---: | ---: |
| Settings | 267 → 205 | 102 → 68 | 96.2 ± 7.4 | 80.1 ± 6.7 |
| Add Game | 264 → 193 | 81 → 62 | 44.2 ± 2.1 | 39.6 ± 4.0 |
| Proton Edit | 365 → 304 | 143 → 128 | 150.7 ± 8.5 | 147.9 ± 5.6 |
| Steam Edit | 348 → 348 | 127 → 126 | — | — |
| Tool Edit | 342 → 281 | 126 → 111 | — | — |

The local comparison alternated original and updated source trees in four fresh processes per revision with five measured constructions per surface per process after a warm-up. It used the NAGO stylesheet, offscreen Qt, a temporary profile, one synthetic game and no installed runners. These are constructor timings only. The Phase 1 benchmark includes showing the dialogs. The Edit timing difference was smaller than the observed variation.

Compared rendered pixels at 100% and 150% using identical profile paths. Each scale covered three Settings tabs, the default Add view, five Proton Edit tabs, four Steam Edit tabs and three Tool Edit tabs. All 32 comparisons matched. This covers the default theme and fixture states. Real desktop rendering, online installers and live GOG authentication still require separate verification.
