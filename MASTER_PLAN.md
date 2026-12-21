# NAGO master plan

**Phase 4 Step 6 implemented. Verify scrolling on real displays and keep the pooled renderer experimental. Phase 1 real hardware verification remains open.**

Keep NAGO’s Python, PyQt6 and SQLite foundation. Preserve its Linux desktop integration, visual identity and existing features. Improve reliability first, then make the code easier to change and measure performance before optimizing it.

**Working principle** — A rewrite must preserve existing behavior unless the owner explicitly approves a change. Pay particular attention to what each switch, dropdown and button passes to the runner.

[Roadmap](#roadmap) · [Compatibility checklist](#compatibility-checklist) · [Original assessment](#original-assessment) · [Performance baseline](#performance-baseline) · [Detailed tasks](TODO.md) · [Tests](tests/README.md)

## Progress log

| Checkpoint | Outcome |
| --- | --- |
| [2807561](https://github.com/DravenFrostfall/Nago-Games-Launcher/commit/2807561) | Library ordering, search and toolbar fixes, faster launch preparation and seven launch tests. This was the assessment baseline. |
| [75e94e8](https://github.com/DravenFrostfall/Nago-Games-Launcher/commit/75e94e8) | Fixed the HDR and Wayland interaction, addressed eight [data-loss findings](docs/data-loss-audit.md) and expanded coverage to 49 tests. Passed at 100% and 150% Qt scale. Hardware checks remain open. |
| 14 Dec 2026 | Completed the [exception handling audit](docs/exception-handling-audit.md). Added 16 failure tests. All 65 tests passed at 100% and 150% Qt scale. Real runner and display checks remain open. |
| 14 Dec 2026 | Completed the [settings persistence audit](docs/settings-persistence-audit.md). Added nine tests and exercised the production Add Game insert. All 74 tests passed at 100% and 150% Qt scale. |
| 14 Dec 2026 | Established [repeatable benchmarks](benchmarks/README.md) and a [40-start baseline](docs/performance-baseline.md). Warm rebuilds reached 1.94 s at 500 games. |
| 14 Dec 2026 | [Removed redundant layouts](docs/layout-cleanup.md) from Settings and Add/Edit. Verified 32 offscreen views and added three regression tests. |
| 14 Dec 2026 | Consolidated shared helpers for Add/Edit storage, runner paths, prefix checks, dialog sections and saved sizes. Added [eight tests](tests/isolated/cases_helpers.py). All 87 passed at both scales and 32 offscreen renders matched the original build. |
| 14 Dec 2026 | Pruned dated comments and retained compatibility notes. Revised 71 tooltips and checked their Qt layouts in light and dark themes at 100% and 150% scaling. All 87 regression tests passed at both scales. |
| 14 Dec 2026 | Centralized JSON settings and atomic updates, including umu timestamps. Added eight tests. All 95 passed at both scales, 32 offscreen views matched and the startup smoke benchmark completed with and without artwork. |
| 14 Dec 2026 | Completed Phase 2 with 13 more tests, including a System Wine regression for disabled controls. All 108 tests passed at both scales. Compared 2,560 Steam launch lines and 32 offscreen views with the pre-step code. All matched. |
| 14 Dec 2026 | Updated graphics API detection before Phase 3. Added [nine tests](tests/isolated/cases_graphics.py) for launcher handoffs, renderer changes and session history. Check Rockstar and Ubisoft games on real hardware. |
| 14 Dec 2026 | Split GameDialog into a 422-line coordinator and [feature modules](nago_launcher/game_editor/). All 121 tests passed at both scales. Compared 92 offscreen views and 20 saved records with e189efa. All matched. |
| 14 Dec 2026 | Split SettingsPage into six feature modules and moved game editor SQLite work into [editor_data.py](nago_launcher/editor_data.py). All 128 tests passed at both scales. All 104 offscreen views and 20 game records matched the Step 1 workspace. |
| 14 Dec 2026 | Extracted [launch and session management](nago_launcher/lifecycle/) from LibraryPage. Added [eight tests](tests/isolated/cases_lifecycle.py) covering a native process, cancellation, shared prefixes, Steam handoff, playtime and restore protection. All 136 tests passed at both scales. |
| 14 Dec 2026 | Completed Phase 3 with shared runner selection, launch plans and environment generation. All 144 tests passed at 100% and 150% Qt scale. Compared 1,344 synthetic launch plans and 2,560 Steam option strings with Step 3. All matched. Real games and displays still need testing. |
| 14 Dec 2026 | [Phase 4 audit](docs/performance-phase4.md) measured 64 startup samples and four interaction profiles. With 1,000 plain games, only 15 cards intersected the viewport. Creating and positioning cards accounted for 99% of the instrumented reload. |
| 14 Dec 2026 | [Startup optimization](docs/performance-startup.md) reduced warm readiness at 1,000 games from 4.22 to 1.79 seconds without artwork and from 5.31 to 2.53 seconds with cached covers. All 148 tests passed at both scales. Recheck first-scroll latency in the grid prototype. |
| 18 Dec 2026 | [Grid prototype](docs/performance-grid.md) used at most 30 cards across nine paired runs. Large libraries loaded faster, but cached-cover scroll latency increased. Benchmark only. |
| 19 Dec 2026 | Prefix overhaul, Stage 1. Added 14 regression tests. Prefix deletion checks Wine files, resolved paths, running processes and the IDs of confirmed sharers. Real Wine and umu verification remains open. |
| 19 Dec 2026 | Prefix overhaul, Stage 2. Launch, Ludusavi, Ren’Py and restore use the same prefix lookup. Exit backups retain the session prefix. Added 11 regression tests for path selection, offline drives and exit behavior. |
| 19 Dec 2026 | Prefix overhaul, Stage 3. Reserve unique installer folders, bound Unicode filenames by byte length and recover interrupted saves without overwriting existing prefixes. Added 16 regression tests. Real installer checks remain open. |
| 19 Dec 2026 | Prefix overhaul, Stage 4. Preserve shared and offline History paths, recheck ownership before recovery, offer a choice of orphan folders and require explicit consent for Trash. Added 15 regression tests. |
| 19 Dec 2026 | Prefix overhaul, Stage 5. Batch dropdown and ownership lookups, move statistics discovery off the UI thread and remeasure only the session prefix on exit. Added nine tests. Median dropdown population fell from 112.7 ms to 2.1 ms in three offscreen runs with 200 Proton rows, half unpinned, and 30 Steam rows with mocked library discovery. |
| 19 Dec 2026 | Prefix overhaul, Stage 6. Shared Wine layout checks, installer detection and path remapping. Rechecked tool selections and installer destinations before saving. Removed obsolete prefix lookup code and added eight integration tests. Live Wine and umu checks remain open. |
| 19 Dec 2026 | Launcher import: Add Game imports games from store launchers installed as Utilities (GOG Galaxy, Ubisoft Connect, Rockstar, EA app, Battle.net) by reading the prefix registry. Imported games borrow the launcher's prefix. The import sources became one dropdown. Added eight tests. Fixed a restyle segfault from garbage collection. All tests passed at both scales. Real launcher prefixes are not yet tested. |
| 19 Dec 2026 | Launcher reliability. Added shared Windows process identification, handoff and exit tracking, targeted Force Terminate, pre-launch snapshots and an early comet reuse check. Real store client tests remain open. Launcher persistence deferred. |
| 21 Dec 2026 | [Thumbnail loading and scrolling](docs/performance-grid.md#step-4--thumbnail-loading-and-scrolling). Prefetch nearby rows in the background. Check fast jumps with detailed art before considering the pooled renderer. |
| 21 Dec 2026 | Manual companion shortcuts. Import a portable folder or link a native app, share it across games and preserve its shortcut through History. |
| 21 Dec 2026 | Steam OptiScaler source selector and per-game deployment wrapper. Simulated Steam launches tested. Hardware verification pending. |
| 21 Dec 2026 | [Continuous scrolling and fast jumps](docs/performance-grid.md#step-5--continuous-scrolling-and-fast-jumps). At 200% scale the production grid's offscreen 95th percentile input turn fell from 29.15 to 7.96 ms. Keep the pool experimental. |
| 21 Dec 2026 | [Idle CPU and memory](docs/performance-phase4.md#step-6--idle-cpu-and-memory). Deferring hover controls saved 31.65 MiB with 1,000 plain games. Hidden prefix indicators stop animating. |

Update the checkboxes and add a dated or linked checkpoint when a milestone lands. Keep the original measurements below for comparison. Record individual bugs and hardware checks in [TODO.md](TODO.md). Follow [AGENTS.md](AGENTS.md) for branch and build stamp rules.

## Roadmap

### Phase 1 — Stabilization

- [x] Expand automated coverage for interacting settings, launch plans, storage and library behavior.
- [x] Audit deletion, backup, restore, prefix management and database integrity. Implement safeguards and failure tests.
- [x] Investigate the save restoration TODOs. Remap known prefix paths on re-add, separate backups by game key and protect ambiguous legacy copies.
- [x] **Audit exception handling.** Start with failed launches and workers that can leave the UI stuck. Trace each failure through cleanup, logging and the next retry.
- [x] **Audit settings persistence.** Exercise Add, Edit, Save, Cancel, Revert, reopen and restart. Compare widget state, stored values and the actual launch command and environment. Include missing dependencies, disabled controls and background configuration updates.
- [x] **Establish repeatable benchmarks.** Record cold and warm runs for startup, library rebuilds, opening dialogs and launch preparation. Track hardware, software versions, library size, artwork, memory, median and variability.
- [ ] Verify real Wine and Proton launches, HDR restoration, Steam detection, post-exit backup ordering, forced termination, scaling and upscaling. Restore into a disposable prefix and verify the save in game. Check Trash on a second drive.

#### Exception handling checklist

1. Inventory broad catches. Distinguish expected Qt teardown and optional probes from failures that lose work or hide a broken feature.
2. Follow database, filesystem and subprocess errors through to user feedback. Check for false success messages.
3. Inject worker errors, cancellation, missing runners and timeouts. Verify signals, enabled buttons and launching or running indicators.
4. Check for orphan processes, database connections, temporary files, display state and prefix settings left behind.
5. Rank findings by severity. Catch specific exceptions where possible, log actionable context without secrets, and reserve dialogs for problems requiring action.
6. Add regression cases for meaningful failures. Verify that retry works without restarting NAGO.

### Phase 2 — Internal cleanup

- [x] Inventory controls, signal connections, defaults, persistence keys and dependencies before removing old layouts.
- [x] Finish the Settings V2 migration. Replace hidden legacy tabs and remove old construction once Save and Revert work directly with the current controls.
- [x] Apply the same review to Add/Edit Game. Measure construction time and widget counts before and after.
- [x] Consolidate repeated helpers and duplicated logic across dialogs, database operations and runner compatibility checks.
- [x] Prune obsolete implementation history. Keep explanations of Wine quirks, Qt bugs and unusual Linux behavior.
- [x] Centralize profile defaults, reads and writes in [config.py](nago_launcher/config.py).
- [x] Separate UI state from application decisions. [Game settings](nago_launcher/game_settings.py) keeps saved choices distinct from temporary display constraints and checks automatic backup eligibility. [Steam options](nago_launcher/steam_options.py) builds the launch line from saved fields and shares [compatibility flags and FPS settings](nago_launcher/launch_options.py) with direct launches. The [library model](nago_launcher/library_model.py) handles filtering and drag order. Prefix location validation lives in [config.py](nago_launcher/config.py).

### Phase 3 — Architectural restructuring

- [x] Split GameDialog by responsibility. [GameDialog](nago_launcher/game_dialog.py) owns Qt lifecycle and construction order. [game_editor](nago_launcher/game_editor/) contains Add and Edit layouts, source selection, general controls, graphics, environment, prefix tools, Steam options, backups, artwork and save validation.
- [x] Simplify [SettingsPage](nago_launcher/settings_page.py) and separate database operations from the editor UI. Global preferences use the JSON configuration layer. Library, History and main window SQL remain for their respective workflows.
- [x] Extract the game lifecycle from LibraryPage. Let the page request launches and receive state updates. Keep filtering, ordering, artwork and cards independent of process management.
- [x] Consolidate runner resolution, launch configuration and environment generation. [Runner selection](nago_launcher/runners.py) feeds the [launch plan](nago_launcher/launch_build.py) and prefix tools. [Environment generation](nago_launcher/launch_env.py) applies switches, global settings and per-entry overrides in that order. [Launch tests](tests/test_launch.py) cover protected variables, missing builds and prefix tools.

Library and Tools each own a LaunchController. Both check the other controller for active users of a shared Wine prefix. Cards receive state updates and can be rebuilt without losing the session.

```text
LibraryPage
└── lifecycle/
    ├── controller.py    Launch preparation, process startup and session state
    ├── monitor.py       Process checks, Steam handoff, playtime and exit cleanup
    ├── graphics.py      Graphics API detection
    ├── termination.py   Shared prefixes, cancellation and forced stops
    └── backups.py       Automatic backups and related hooks
```

### Phase 4 — Performance

- [x] Compare startup, memory, settings creation, background scheduling and large-library behavior with Phase 1 measurements.
- [x] Improve startup and initial library loading. Create cards in the grid and defer placeholders and unused badges.
- [ ] Profile real UMU, Proton and Wine launches. Separate time in NAGO from runner startup, runtime updates, prefix initialization and the game itself.
- [x] Prototype a virtualized card grid only if measurements justify it. Compare 1,000 individual widgets with a reusable pool for visible rows and a buffer. The original estimate of 20–40 visible cards depends on the viewport.
- [x] Measure filtering, resizing, theme changes and scrolling in the prototype.
- [x] Move cached thumbnail decoding off the UI thread, bound retained artwork and narrow shadow painting to affected rows.
- [x] Measure continuous scrolling and jumps, reduce production grid repainting and test hover, drag ordering and launch targeting offscreen.
- [x] Measure idle CPU, hidden prefix animation and repeated dialog use. Defer per-card hover controls.
- [ ] Verify real display pacing, hover animations and mixed-scale transitions. Before any pool rollout, resolve its scrolling cost and implement and test live dragging and selection.

### Phase 5 — New features

- [ ] Expand features incrementally once the affected components have reliable tests. Keep advanced options discoverable and the basic launch flow straightforward.

## Compatibility checklist

| Priority | What must survive changes |
| --- | --- |
| Critical | Prefix ownership, shared or borrowed prefixes, recovery, external drives, sandbox visibility, deletion safeguards and database migrations |
| Critical | Manual and automatic save backups, restore destinations, History, collisions, incomplete copies and rollback |
| Critical | Native, Proton, Wine and UMU command construction, installed runner selection and fallback, quoting, environment precedence and protected variables |
| High | Add/Edit persistence, remembered preferences, disabled controls, Wayland, HDR, Gamescope, AI upscaling, System Wine and Steam launch options |
| High | Steam handoff, GOG integration, child-process tracking, exit and crash cleanup, post-exit commands, Wine registry and HDR monitor restoration |
| High | Search, filtering, category order, hidden cards and drag-and-drop |
| Medium | Theme changes, display scaling and visual behavior on Wayland and X11 |

Use small, independently testable changes on `develop`. Run the [regression suite](tests/README.md) and record relevant manual checks. Offscreen tests cannot establish actual game startup time, visual fidelity or hardware behavior.

## Original assessment

These are subjective engineering ratings at the seven-test baseline. They are historical context, not current scores.

| Area | Rating / 10 | Reason |
| --- | ---: | --- |
| Foundation | 8 | Solid technology choices |
| Features | 9 | Broad Linux gaming support |
| UI design | 8 | Distinct visual identity and attention to detail |
| Code organization | 6 | Modular structure with oversized classes |
| Code cleanliness | 5.5 | Legacy implementations and accumulated workarounds |
| Performance | 7 | Useful optimizations with scaling concerns |
| Dependency footprint | 9 | Few main Python dependencies |
| Maintainability | 5.5 | Interconnected UI, storage and runtime behavior |
| Error handling | 6 | Defensive code sometimes hides failures |
| Automated testing | 2 | Seven tests at the original review |
| Future potential | 9 | Strong base for gradual improvement |
| **Overall** | **≈7** | **Continue developing the existing launcher** |

### Size and complexity

The baseline contained **47 Python modules**, **46,577 source lines** including comments, **2.4 MB of assets** and **127** instances of the exact silent `except Exception: pass` pattern. Some catches are appropriate during shutdown or optional integrations. The four largest modules accounted for roughly **39%** of source lines.

| Module | Original lines | Review focus |
| --- | ---: | --- |
| game_dialog.py | 8,645 | Split responsibilities and protect control interactions |
| library_page.py | 3,837 | Separate cards, game sessions, backups and prefix management |
| settings_page.py | 3,144 | Remove redundant layout construction |
| main_window.py | 2,692 | Simplify coordination |
| art_dialogs.py | 2,042 | Review boundaries |
| cards.py | 1,740 | Review widget cost |
| combos.py | 1,515 | Review repeated controls |
| saves_ui.py | 1,302 | Reasonable scope at baseline |
| prefix.py | 1,169 | Separate mixed responsibilities |
| tools.py | 1,153 | Separate mixed responsibilities |

The largest GameDialog methods were `_build` (1,795 lines), `_build_edit_v2` (722), `_save` (471), `_run_exe_in_prefix` (324) and `_build_backup_card` (303). The main risk is how changes to one control can affect saved preferences, another control and the final launch environment.

### What to keep

- **Low dependency overhead.** Python, PyQt6, SQLite, requests and Pillow support a native, local application without a mandatory server or embedded browser. Reconsider the stack only if measurements justify the migration cost.
- **Useful feature breadth.** Preserve visual novel support, save management, HDR, OptiScaler, MangoHud, Gamescope, GOG and advanced compatibility options.
- **Existing optimizations.** Keep asynchronous thumbnails, artwork caches, deferred startup, incremental card updates, background workers, cached display and configuration reads, daily UMU update scheduling, on-demand process polling and shared-prefix awareness.
- **Focused modules.** Use backup_engine.py, launch_build.py, case_clash.py, processes.py and display.py as examples when separating logic from widgets.

Dependency overhead was low, feature complexity low to moderate, and internal duplication moderate to high. The best cleanup opportunities were redundant layouts, repeated helpers, scattered compatibility rules and overlapping database access.

## Performance baseline

See the [repeatable measurements](docs/performance-baseline.md) for current results. The historical figures below are retained for context.

These were individual measurements from a cloud environment using offscreen Qt and a fresh profile. Stage durations and cumulative milestones overlap. Do not sum them.

| Startup measurement | Time |
| --- | ---: |
| Python and application code | 127 ms |
| Qt initialization and theme | 316 ms |
| Main window construction | 105 ms |
| Window visible, cumulative | 597 ms |
| Settings construction | 196 ms |
| Application ready, cumulative | 848 ms |

| Synthetic library without real artwork | Synchronous rebuild |
| --- | ---: |
| 50 games | 139 ms |
| 250 games | 563 ms |
| 500 games | 846 ms |

The original grid built a widget for every game, including offscreen entries. These results justify investigation. Repeat measurements with representative artwork and real hardware before setting performance targets or adopting virtualization.
