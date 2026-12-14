# Data-loss audit

Reviewed develop at 2807561 on 14 December 2026 with the local Wayland dialog fix and regression suite present. The findings below describe the original build. The following changes address them in the working tree. Priorities reflect the potential scope of loss and how easily it can happen.

## Changes on develop

- **1 and 4** — Prefix removal is opt-in and uses Trash. A failed Trash operation leaves the folder on disk. Removal checks live and archived claims, captures the directory identity before confirmation and verifies it again before cleanup. Startup moves old path-only jobs to `quarantined_wipes` in config.json. Interrupted jobs require manual review.
- **2 and 3** — History retains the prefix and its location even after successful backup. Moving the entry is a single SQLite transaction. Cleanup starts after commit. Unavailable ownership information blocks deletion.
- **5 and 6** — Raw copies live under `gamesaves/games/<key>/raw/current`. The previous complete snapshot stays in `previous` for manual recovery. A missing or empty configured source aborts the new backup. Legacy title-only folders remain on disk. Restoring a legacy raw copy requires explicit confirmation.
- **7** — The picker identifies a snapshot by folder, title and version. The selected version's final destinations are checked before writing. A failed restore attempts to put the original files back. If rollback fails, retain the numbered files and `files.json` in `gamesaves/recovery` for manual recovery. Rollback covers the previewed files only. It needs enough free space for the original files and does not guarantee recovery of registry changes or automatic recovery after a power cut.
- **8** — Startup preserves existing legacy records in the SQLite table `legacy_playtime_archive`. They stay separate from active History. Earlier builds may already have cleared older records.

## Evidence and limits

Tests used disposable Linux home directories, real SQLite databases, offscreen Qt, and fixture save files. Probes intercepted destructive prefix operations at the job or filesystem boundary. They simulated missing software, backup results, disk errors, and dialog choices. A scheduled wipe shows that NAGO authorized deletion. It does not prove that the operating system would allow it. No user library, installed game, actual Trash, or live Ludusavi process was used. This was a targeted audit, with no power-cut or concurrent stress testing.

Original source references are relative to nago_launcher at 2807561. Regression coverage is in tests/isolated/cases_safety.py and cases_storage.py.

## Critical

### 1. Delete Prefix can target unrelated personal folders

`library_page.py:3151–3285`, `prefix.py:340–342,1054–1077`, `main_window.py:1799–1826`

A stored custom path is trusted directly. With a fixture row pointing to Documents and a simulated confirmation, Delete Prefix passed Documents to the deletion helper. The regular removal guard would reject that path. Separately, with gio unavailable the helper called recursive deletion. The two-prefix conflict dialog promises Trash but uses this same fallback. Choosing Use Old also discards the new prefix before committing the replacement path.

**Acceptance test** — Refuse protected roots, ambiguous ownership, invalid prefixes and changed targets even after confirmation. A failed Trash operation must preserve both folders. Force a database failure during Use Old and verify the original install remains usable.

### 2. Move to History can erase the only saves

`library_page.py:2659–2776`, `backup_engine.py:274–279,575–593`

A disposable owned prefix containing a save was queued for deletion with Ludusavi unavailable and no custom paths. The code treats an unverified absence of saves as “none” and keeps the prefix only for “failed”. A simulated result with one file and anyFailed true also returned “ok”. File counts exclude ignored files but do not establish success. The entry is already removed before the backup runs.

**Acceptance test** — Keep the prefix when tools are missing, discovery is inconclusive, files are missing, or any backup fails. Verify the backup before scheduling cleanup. Keep the original prefix location recoverable from History and require separate confirmation to discard unverified saves.

## High

### 3. Database errors can authorize file deletion

`removal.py:218–229,378–428,551–613`, `library_page.py:2509–2535,2598–2621,2659–2669`

A SQLite trigger that aborted DELETE left the row present while Remove still scheduled a wipe. Artwork and logs are processed before SQL succeeds. Separately, a simulated locked database produced an empty ownership list and the install check accepted the candidate. History insertion and library removal use separate commits.

**Acceptance test** — Abort on any ownership read failure. Commit History insertion and row removal together before touching artwork, the UI or game files. Inject read, delete and commit failures and assert all original data remains and no wipe is scheduled.

### 4. Deferred wipes can delete a prefix now in use

`removal.py:496–525,624–652`, `library_page.py:2540–2578`

Passing a prefix still referenced by a live database row into the pending wipe handler reached recursive deletion. The queue stores paths alone. The handler resolves them again and accepts broad NAGO subdirectories or recognizable Wine prefixes without checking current claims. A reused path or redirected link can therefore invalidate earlier consent.

**Acceptance test** — Queue a wipe, then reassign, replace or symlink the folder before retry. Refuse all three. Bind jobs to the approved entry, resource type and directory identity, recheck current ownership, and quarantine legacy jobs that cannot be verified.

### 5. Raw backups can replace another game's saves

`saves_ui.py:619–715,731–758`, `removal.py:306–344`

Demo and Demo. shared a sanitized folder. Restoring Demo returned the other entry's bytes. Backing up X also removed the independent X.old backup because the swap uses predictable sibling names. The current Ludusavi engine already separates new backups by key and kind (`backup_engine.py:56–62`). The collision is in raw copies and title-based legacy handling.

**Acceptance test** — Give each entry a stable backup key, use private staging directories and serialize writes per key. Round-trip identical titles, renamed entries and suffix collisions. Preserve ambiguous legacy folders until the user assigns them.

### 6. A partial raw backup replaces the last complete copy

`saves_ui.py:655–699`, `library_page.py:2719–2734`

After backing up files A and B, removing B and backing up again reported success with one file. B disappeared from the backup. History also filters missing paths before dispatch. The existing zero-file safeguard only protects fully empty runs.

**Acceptance test** — Disconnect one configured source and verify the last complete snapshot remains recoverable. Distinguish intentionally removed paths from unavailable ones. Retain a previous generation before promoting a new snapshot.

### 7. Restore can understate overwrites and leave mixed saves

`backup_engine.py:703–719,746–768`, `game_dialog.py:5178–5207`, `saves_ui.py:136–142,731–759`

The picker uses the first version's preview for all choices. A source marked Same redirected to a different existing file yielded zero overwrites. The dialog says no files exist. The engine previews the selected version again but does not ask about newly discovered conflicts before forcing writes. Separately, failing the second raw copy left the first file overwritten and the second unchanged. History restores custom path strings verbatim (`removal.py:740–760`), so paths into a retired prefix can also target the wrong location.

**Acceptance test** — Preview the chosen version against final destinations, confirm changes, remap only proven old-prefix paths and preserve external paths. Interrupt a two-file restore after one write and recover both pre-restore files from a rollback copy.

## Medium

### 8. Startup permanently clears the legacy archive

`db.py:402–412`, `main_window.py:1829–1836`

A seeded legacy archive entry with 500 minutes disappeared after initialization without a corresponding History row. This is intentional retirement in the code, but an upgrade can lose historical playtime and settings. Some code still queries the retired archive. This finding concerns older archived entries, not current library rows.

**Acceptance test** — Preserve an export or migrate archival data once without silently reapplying forgotten settings. Run initialization twice and verify no duplicates or losses.

## Existing protections and follow-up

The existing suite covers migration repeatability, foreign keys, shared and borrowed prefix checks in normal removal, empty restore refusal, and separation of modern Ludusavi backups. The fixture database passed integrity_check and foreign_key_check even after the failed deletion probe. SQLite consistency alone cannot detect missing files or a misleading success message.

Before a stable release, exercise a real Ludusavi restore into a disposable Wine prefix, verify the resulting save in game and check desktop Trash on a second drive.
