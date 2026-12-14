# Phase 1 exception handling audit

Reviewed on develop against `282db8c`. The review prioritized failures that could lose work, trigger premature cleanup, report success incorrectly or block a retry.

## Findings and changes

| Priority | Failure | Recovery in this change |
| --- | --- | --- |
| High | A failed settings write could truncate config.json. | Serialize first, write a temporary file in the same directory and replace the old file before publishing cache changes. Save reports the failure and allows a retry. |
| High | Library edits could commit some fields before a later database write failed. | Keep the main update, legacy graphics setting, tool prefix and playtime in one SQLite transaction. Warn on failure and leave the card unchanged. Artwork and other independent dialog operations remain separate. |
| High | A process polling exception could trigger exit actions for a live game. A denied stop could discard tracking. | Preserve tracking and DPI state on uncertain results. Retry polling and limit repeated warnings. |
| High | Partial backups could advance success metadata. A failed custom path write could leave the UI using unsaved paths. | Report incomplete backups, preserve previous success information and stop dependent work when paths cannot be saved. |
| High | A failed Wine registry command could clear the pending DPI restore. | Check command results and keep recovery information for retry. Defer startup recovery for inaccessible registries and preserve unreadable recovery files. |
| Medium | Worker startup errors could leave cards, controls and job references stuck. | Route synchronous start exceptions through failure handlers for launch, backup, restore and prefix operations. Release worker references and unwind launch state. |
| Medium | Failed probes could skip hooks, and nonzero exits could look successful. | Isolate optional probes, warn on hook errors and report Winecfg and Winetricks failures. Optional hooks remain nonfatal. |
| Medium | Cancellation and setup errors could leave resources behind. | Skip spawning a cancelled prefix job, wait for the child after an output stream error and clean up failed Ludusavi session creation. |
| Medium | Diagnostic output could include user commands or credentials. | Omit raw hook commands and mask common credential names in launch arguments and environment diagnostics. The runner receives the original values. |

## Inventory

Python AST counts across 49 files, covering nago.py and nago_launcher/*.py. Broad means a bare except or a handler catching Exception directly. Silent counts only those broad handlers whose entire body is pass.

| Measure | Baseline | After changes |
| --- | ---: | ---: |
| All exception handlers | 683 | 697 |
| Broad | 414 | 405 |
| Silent broad | 124 | 115 |

The inventory guided targeted review. Some handlers tolerate Qt objects disappearing during teardown, optional probes failing or logging becoming unavailable. Keep those fallbacks where recovery is safe. Remaining handlers have not all been individually fault-tested. A broad cleanup handler that re-raises also counts as broad.

## Verification and limits

[16 new regression tests](../tests/isolated/cases_errors.py) cover injected exceptions, nonzero exits, timeouts, cancellation, rollback, cleanup, retries and redaction. The full suite passed at QT_SCALE_FACTOR=1 and 1.5 with 7 launch tests and 58 isolated profile tests per run. The profile wrapper is counted only through its child tests.

Run `python -m unittest discover -s tests -v` at each scale. For a hardware check, launch a real umu game with HDR and a scaled Wine tool, then verify monitor and prefix state after normal exit, failed launch and restart. Check real process handoffs and GOG integration separately.

The tests simulate process and display failures. They do not establish native thread exhaustion behavior, power-loss durability or hardware compatibility. Atomic replacement cannot resolve concurrent edits by itself. Unrecognized secret names and arbitrary child output may still contain private data. Review logs before sharing them.
