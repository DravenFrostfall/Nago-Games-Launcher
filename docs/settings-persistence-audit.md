# Settings persistence audit

Phase 1, 14 December 2026 on develop. Reviewed Add, Edit, Cancel, Save and Revert through Qt controls, SQLite, config.json and launch preparation.

## Findings and changes

| Priority | Observed risk | Change |
| --- | --- | --- |
| High | Add Game skipped MangoHud and the FPS cap even though Edit saved both. | The initial insert now includes both, along with rating and legacy DirectX state. The saved row feeds the first launch. |
| High | A tool could be committed before its shared prefix was pinned. A failed second write left a default ownership flag. | Insert the chosen path and ownership with the tool. A borrowed prefix starts unowned. |
| High | Two threads could read the same configuration, then overwrite each other's changes. The Proton picker also held a snapshot across a modal dialog. | Serialize reads and writes within the process. Merge only the keys owned by installers, migration, geometry and picker updates. Copy nested data so unsaved edits cannot leak into the cache. |
| Medium | Cancel left the OptiScaler manager changed on the reused Settings page. A later unrelated Save could commit it. | Initialize and revert the dropdown from the same saved setting. |
| Medium | Settings rejected a prefix root beginning with an environment variable that launch would expand. | Resolve a leading variable before validation and save the resulting absolute path so a desktop restart does not depend on the terminal environment. Relative roots remain invalid. |

## Regression evidence

- [Dialog tests](../tests/isolated/cases_dialog.py) now exercise the production Add Game insert, including the UMU default. Reopen checks cover MangoHud, FPS, shared tool prefixes and Cancel. Launch plans verify global values containing equals signs and per-game precedence.
- [Settings tests](../tests/isolated/cases_settings.py) exercise Cancel followed by Save, disabled tray options, a picker overlapping a background update, 24 concurrent updates, nested cache isolation and prefix validation. A fresh interpreter checks theme, environment, OptiScaler and Wine DPI settings.
- Existing cases cover missing dependencies, HDR and Wayland, Gamescope, upscaling, Steam options, failed settings writes and database rollback.

All 74 tests passed at 100% and 150% Qt scale (7 launch tests plus 67 isolated tests). Run `python -m unittest discover -s tests -v` with QT_SCALE_FACTOR set to 1 and 1.5.

## Limits

The tests use disposable profiles and offscreen Qt. They inspect generated commands and environments before execution. Real Wine, Proton, Steam and display behavior still need hardware checks. The lock protects threads in one launcher process. Concurrent external writers and multiple launcher processes remain outside this guarantee. Previously discarded settings cannot be reconstructed from the database.
