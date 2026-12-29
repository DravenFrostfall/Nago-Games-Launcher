# NAGO handoff

_Last updated 29 Dec 2026 by Claude Code on `develop`._

Read before each task. Refresh with every change set per [AGENTS.md](AGENTS.md).
Keep unresolved checks from both tools until verified.

## Where to resume

Everything through 28 Dec is merged to `main`, at the owner's request. The Custom
paths backup fixes of 29 Dec are only on `develop`. Continue there. Check Git for
later changes and follow the build and branch rules in [AGENTS.md](AGENTS.md).

- **ReShade, 22 Dec** — Built for Proton, GOG and Steam, see "ReShade" below.
  The download was run against the real reshade.me (6.9.1). No game has run
  with it yet: see TODO.md. Vulkan support is planned there, parked by the owner.
- **Performance** — [Idle CPU and memory improvements](docs/performance-phase4.md#step-6--idle-cpu-and-memory) are in place. Keep the production grid. Test fast scrolling, 200% artwork,
  mixed-scale moves, tray restore and a long session on KDE Wayland.
- **Launchers** — Stage 7 hardware measurements are in progress. RDR2
  restarted after Rockstar sign-in and tracking survived the gap. Collect three
  Play-to-menu timings and preserve runner tracking. Playtime now follows the
  game itself (see Windows sessions), untested with a real launcher. "Open when NAGO starts"
  for launchers was built and removed on 22 Dec at the owner's request. Don't
  prelaunch store launchers, see [why](docs/launcher-startup.md#decision).
- **Data safety** — All six prefix stages, cross-store import, durable playtime,
  previous-install save discovery and local recovery copies are implemented.
  Use disposable data to verify removal → reimport → restore in a different
  prefix. Check playtime, last session, last played and the actual save destination.
- **Steam and tools** — Verify the generated Steam launch line, OptiScaler
  and OptiPatcher deployment and cleanup on real Proton. Check monthly tool
  updates online and offline. Companion shortcuts are complete and owner-tested.
- **Whole-app review, 22 Dec** — Fixed quitting (comet, HDR, Utilities
  warning), tray, damaged settings, Steam account and key logging, old Python
  deletes and lost playtime. See "Quitting, tray and startup" below. Tests are
  in cases_quit.py. None of it has run on a real desktop. The UI modules were
  covered by tools and screenshots, not read line by line.
- **Artwork review, 25 Dec** — Covers, heroes and icons now share one route, art_store.py.
  An ArtJob downloads or reads a picture on its own thread into covers/pending,
  then save_art moves it over the old one. Choosing again cancels the job, so the
  last choice wins. Don't write into covers/, heroes/ or icons/ anywhere else.
  ArtEdits holds Add and Edit's picks until Save. A download still running then
  finishes into the game. Pages refresh from art_store.events.
  hero_path "-" means removed on purpose: never fetched or auto-picked again.
  Covers are shrunk to fill 2000 × 3000, small icons enlarged to 64 px. Icons saved
  before this stay small until picked again. CoverPickerDialog has no button left.
  Tests are in cases_artwork.py, with stand-in downloads: see TODO.md.
- **History review, 25 Dec** — Owner's decision: History keeps a game's name,
  playtime, cover, icon and saves (rating, categories, companion, launch arguments,
  Steam options and prefix stay as before). Don't make it a full settings restore.
  Hidden games stay hidden there, and the eye button shows them. Remove from History
  uses RemoveEntryDialog: history_entry gives the row the ID "history-N" that the
  ownership checks know it by. A merge drops the older entry only when
  history_leftovers finds nothing on disk that it alone points to, otherwise the
  entry stays on purpose. HISTORY_BACKUPS blocks a removal while saves are still
  being backed up. sweep_shader_caches clears caches that older versions left.
  Rows are reused, so call _icon_changed when only the picture file changed.
  Tests are in cases_history.py.
- **Protonfixes, 27 Dec** — On by default, one switch in Settings › Wine & Proton
  (key "protonfixes"), no per-game switch. protonfixes.py matches a GOG or Epic game by
  store ID against umu-database.csv inside the Proton build in use, never by name.
  apply_protonfix then sends GAMEID and STORE. Every other launch keeps
  PROTONFIXES_DISABLE=1, and so do installers and Run in Prefix. A typed
  PROTONFIXES_DISABLE wins either way. GAMEID makes umu export the Steam copy's
  SteamAppId, so _steam_env_appid ignores processes that have UMU_ID. Lookup was
  checked against the real GE-Proton 10-34 and 11-19. No game has run with it: see TODO.md.
- **Rating switch, 28 Dec** — Settings › Rating hides the stars on cards only. Edit Game
  always shows them.
- **Startup and quit review, 25 Dec** — Done, see "Quitting, tray and startup".
  Tests are in cases_quit.py. Bringing NAGO forward was checked in a real KWin 5.27
  without a screen. Logout, a real installer and comet still need a desktop: TODO.md.
- **Automatic tests** — .github/workflows/tests.yml runs the suite on every
  push to develop and main (Python 3.10 and 3.14). Check it after pushing.
  test_profiles.py runs each cases_*.py file in its own process, side by side.
  DesktopCase loads the bundled Inter font: a computer without it measured
  other widths.
  requirements.txt holds the tested version range: raise the upper bound only
  after the suite passes. README screenshots (.webp, Display tab: Witcher 3) are the owner's own from
  22 Dec. The unused June ones were deleted at the owner's request.
  main has the same four in a screenshots-only commit, no app changes. Merging
  develop is therefore no fast-forward, but has no conflicts.
- **Menu shortcut** — add_to_menu.py writes nago-launcher.desktop and replaced
  the hand-edited template. It checks that the chosen Python can import NAGO's
  packages, since Terminal=false hides that error. An older shortcut is kept
  as .bak. Tried from an odd folder name with `gio launch`, not on KDE yet.
- **Proton fixes, 22 Dec** — proton_features.py asks the chosen build what it
  supports by looking for the variable in its files, so there are no version
  lists. Force GStreamer and SDL controllers grey out where they do nothing.
  legacy_dx is 0 (whatever the build does), 1 or -1 (off): GE-Proton 11-14+
  has it on by default. The owner chose to keep the name Legacy DirectX, with
  "For DirectX 3 to 8" under it. Showing a switch as off never changes the saved
  choice. The esync switch is gone (Proton 11 removed esync). A game or Steam
  entry that had it off keeps PROTON_NO_ESYNC=1 in its Env field. Checked
  against the files of GE-Proton 10-34 and 11-19 and Proton-CachyOS
  11.0-20261204, no game run yet.
- **Latest verification** — The full suite passed offscreen on Python 3.10,
  3.13 and 3.14.
  Old and new screenshots of Dark, Light and Midnight matched apart from
  the wider theme bar. Paper was checked in the library, History, logs,
  Settings, Add/Edit Game, menus, tooltips and message boxes. Real desktop
  checks remain open. The 22 Dec readability change was measured and compared
  in all four themes with the indigo and yellow accents, offscreen only.

See the [test guide](tests/README.md) and
[open hardware and X11 checks](TODO.md). Expand the relevant notes before editing.

<details>
<summary>Appearance, settings, Steam and companion apps</summary>

**Midnight** — Settings → General → Theme stores `midnight` as a
third built-in choice. Keep the dark/light widget mode separate from the
palette. Update DARK_TOKENS in place for modules holding references.
Midnight surfaces have a subtle blue tint. Cards are #22262d (owner). In Dark, input fields show as #161719 (owner).
Buttons use BTN_BG and BTN_BORDER, greyed-out accent buttons PRIMARY_OFF_*. Edit Game's cards use PANEL_BG: the Settings
grey in Light, #efe7d8 on #fffcf5 in Paper, so fields and buttons stand out (owner).
Off switches in Light and Paper are dark enough to see on those cards (owner).
Keep the sidebar and toolbar dividers softer than hover fills via the Midnight BORDER3 and SEPARATOR tokens.
Theme and accent share a preview timer. Cancel restores both. Refresh live
icons from _apply_stylesheet on palette changes, including preview and revert.
Pass a (dark, light) pair to ph_icon for themed colours. Literals stay fixed.
Keep the original colour request in the icon cache key. Identical pixels in
Light can mean different colours in Dark. Check Cancel, the Save icon,
actions, labels, Proton picker rows and spinner restoration in cases_settings.py.
Test switching while maximized and restoring from the tray on KDE Wayland.
NAGO saves normal geometry and maximized state. KWin controls placement on
Wayland. Its Remember position rule is a desktop setting, outside NAGO.
KWin places a window over NAGO only if it has a parent. One without can open
on another monitor, so _NAGODialog falls back to the open dialog or main window
(_nago_window). Checked on KWin 5.27 and 6.6 with two virtual screens: message
boxes, Settings, Add/Edit, right-click menus and tooltips. After hiding to the
tray, KWin picks the monitor NAGO returns on.
A KWin position rule for the class nago-launcher also moves every NAGO dialog to
that spot, even onto another monitor. Reproduced on 6.6 with Apply Initially. The
rule needs window title "NAGO", exact match, so keep the main window's title.
The owner still sees the bug on 23 Dec: awaiting whether such a rule is set.

**Paper** — `paper` is a warm palette on top of the light theme, so
_current_theme() still says "light" (theme.LIGHT_THEMES). _paper_tint maps every
near-neutral light grey through one ramp (_PAPER_RAMP). Wrap new light literals
in painters with _light_tint, as _tint does for dark. _t() does it already.
LIGHT_TOKENS is updated in place like DARK_TOKENS. The tests require
4.5:1 for all text and accents in Paper. The theme bar and accent swatches share a
365 px right edge. More themes need another layout, since four names fill it.
For before/after screenshots run both versions from the same folder path.
Offscreen Qt picks Inter Regular or Medium depending on it.

**Readable text** — Dim text has minimum contrasts per theme, tested in
test_dim_text_stays_readable_in_every_theme. Don't fade it below them. TEXT6 is
for text only. Borders that used it take BORDER_STRONG. Read greyed-out and hint
colours from the tokens instead of repeating the hex. Accents used as text go
through _accent_text: darker on Light and Paper, the lighter variant on the dark
themes. Text on an accent fill uses _on_accent / __ON_ACCENT__, icons there use
ph_icon(..., ON_ACCENT). A test checks every primary button. Yellow and sky get dark text (owner's choice). The rest
stay white.

**Quitting, tray and startup** — SIGTERM, SIGHUP and SIGINT (logout, shutdown,
Ctrl+C) reach quit_from_signal: saved like a normal quit, nothing asked.
A start and quit with nothing changed writes only a new terminal log: the open page
is saved at quit, merge_save_config skips identical profiles, and the licenses
of downloaded tools ship in licenses/ (add one there with each new tool).
The one request at startup is Steam playtime, only with a key and Steam games.
Keep it that way.
nago.py claims the lock in instance.py before it imports the app, so keep that file
free of Qt. The second start sends "raise" plus XDG_ACTIVATION_TOKEN, which KWin
needs to bring NAGO forward, and takes over when nobody answers.
closeEvent never waits: workers are disconnected, not stopped or killed. Work that must
finish keeps NAGO running out of sight (quit_must_wait: writes_saves workers and
FinishThread, used for removals). Installers and tools in a prefix are asked about
(program on the worker) and survive, because run_logged puts a small process between
them and NAGO. Don't pipe them straight into NAGO again.
comet gets SIGINT in closeEvent and app._run_app waits for its achievement upload
(finish_comets) after the event loop ends and the lock is given up. Never sweep
comet inside closeEvent: that killed it mid-upload. The sweep spares a comet whose
own NAGO is still alive, and spawn_comet waits for that one to finish.
With an HDR game running, hand_over_hdr starts a small shell process that
outlives NAGO and restores SDR once the game's processes are gone. A second HDR
game started from a reopened NAGO can still be switched to SDR by it.
Without a system tray NAGO minimizes or quits instead of hiding.
_show_as_it_was keeps the window maximized. Only startup may move a damaged
config.json aside (set_aside_damaged). Other reads still raise and never
replace it. Session and launch log lines pass through redact_urls.
A failed final playtime write is retried by _save_unsaved_playtime.
Still check on real hardware: quit during a GOG game with comet and during an
HDR game, tray restore while maximized, and a Steam game with long shader
processing (_steam_shaders_busy looks for fossilize_replay).

**Field height** — Use theme.FIELD_HEIGHT (34 logical px) for single-line
fields, searches, dropdowns and choice bars. The app stylesheet accounts
for padding and borders. Keep multiline editors and navigation independent.
See cases_dialog.py for the rendered height check.

**Steam OptiScaler** — load_options turns the old opti_dll (Proton's copy) into
opti_nago. A line already pasted in Steam keeps Proton's until replaced. Re-copy
the full generated line to Steam. WINEDLLOVERRIDES previews the loader and
--nago-dll marks only NAGO's addition so the wrapper can adjust ASI Auto or
skip deployment. History keeps steam_opts and steam_opti_id for the same
App ID so old Steam lines and per-game INIs still work. Removing the History
row drops the INI, unless another entry uses that id. Keep the Steam handoff
unchanged. Require a unique game executable, preserve existing overrides
and skip conflicting files or symlinks. Never nest the wrapper or hardcode a
list of loader DLLs. Deployment journals exact links before creation and retains offline
records. The cleanup watcher waits for a quiet prefix or persistent helpers.
See logs/steam-optiscaler-<appid>.log and cases_steam_opti.py. Still verify
real Steam Proton, pressure-vessel visibility, Insert, plugin loading, INI save,
handoff, normal exit and Steam Stop.

**ReShade** — reshade.py downloads it and puts it in place. The links go into
OptiScaler's deployed.json, so there is one cleanup for both: never give
ReShade its own journal. With NAGO's OptiScaler on (reshade_deploy's opti_gen)
it joins that record as ReShade64.dll with LoadReshade=true for that run only,
since both want dxgi.dll. RESHADE_BASE_PATH_OVERRIDE keeps ini, presets and log
in tools/reshade/games/<id>, never in the game folder. That folder goes to
the Trash when the game is deleted or moved to History (owner: nothing may be
left behind, presets included). effects/ is the user's apart from the two _PACKS.
The setup exe is only read as a zip, never run. The version comes from GitHub
tags. The files exist only on reshade.me, without published checksums.
d3dcompiler_47 is pinned to a mozilla/fxc2 commit and hash. Steam keeps the
choice in steam_opts ("reshade"). Other types use the games.reshade column.
The Steam line previews ReShade's names like OptiScaler's: --nago-dll lists what
NAGO added, and the wrapper swaps them for the ones the real exe needs.
The warning sits under the row, in ReShade's own card (owner). Add-on shows its
ban risk there too, never as a popup (owner). It also says when OptiScaler
loads ReShade, since WINEDLLOVERRIDES then has no name for it, and Load as is greyed out on
Auto with the user's pick kept (owner). Keep all tooltips and
status text to one plain, short sentence (owner). Open → ReShade Folder exists only after a first run, so don't
point there from the tooltip. See cases_reshade.py.
Next to other mods: names compare case-insensitively (_own_file), and messages
name the file as it is on disk plus its ProductName. Auto moves from a taken
dxgi.dll to d3d11/d3d12.dll, but never next to another ReShade or a user's own
OptiScaler. A typed-in Proton OptiScaler keeps its name (proton_opti). _free_folder stops
two entries sharing a folder from cleaning up each other's links. ReShade failing
halfway takes out only its part (_take_back). [NAGO] AddonPath in ReShade.ini is
what NAGO set, so a folder the user picked is left alone.
The row checks the folder again when Edit Game gets focus back. With another
ReShade in the folder (describe_reshade is certain), NAGO's stays out and Load as is
greyed out (owner). It may belong to a mod: never tell the user to delete it.
Play merges ReShade's and OptiScaler's names into WINEDLLOVERRIDES. The
Environment variables field shows and updates them live (EnvField, owner), but
they are never stored: save and run own_text(), not text().
The API seen last time is always one launch behind, so it never blocks ReShade
or its names (owner): Vulkan or DirectX 8 last time is only a note in the row.

**Game tab** — Cards like Display's: files, store page, companion
app, ReShade, footer. NW.js's switch sits beside the exe caption to save a row.
The name in the banner is 23px in Add and Edit (owner). The program
and the install folder are editable dropdowns (path_fields.py). The line's
text() is always the full path. The short path is only painted while it isn't
being edited, so never read the label. The program list is scanned in the
background and never walks a home folder or a whole drive. The folder list only
offers folders inside the install folder: one above it would be the whole
library. No "Open folder" there, the card's right-click menu has it (owner).
Steam's fields stay plain and read-only. The tab scrolls on screens under
about 885 px high (Steam, warning showing) or 845 px (others). See cases_path_fields.py.

**Steam Edit Game** — Keep the title and App ID in one read-only field,
including uninstalled games. Use Open → Game Folder from the card. Keep
“Managed by Steam” beside Install folder. Omit the Steam store URL field.
Open → Store Page uses the App ID. Leave room for the companion dropdown
and graphics API footer (always shown, "Unknown API" until a run). See cases_dialog.py.

**Companion apps** — Edit Game → Game lists Link first for mod managers.
Link runs the original on the game filesystem so hardlink deployment works.
Import copies the chosen folder on Save, including local modules and data.
External configuration and system dependencies stay outside. Reuse an existing
managed app directly. Ask only for a folder name conflict. Click the selected
name to rename the shortcut, × to unlink. Open → Companion Folder shows files.
The companions table keeps managed paths and original names
independent of games. Seed once from games and History. Never guess an entry
script. Renaming or clearing edits only that game’s shortcut. Keep
NAGO_HOME/companions independent and permanent (AGENTS.md).
The card launches the app detached below Launch. No playtime or game hooks.
The owner confirmed companions work. The separate proposal to start and
stop Utilities with games is off the roadmap. See cases_companions.py.

</details>

<details>
<summary>Recovery copies, playtime, saves and prefix ownership</summary>

**Profile recovery** — recovery.py keeps ten verified local copies under
NAGO_HOME/recovery. Run only on removal, move to History, explicit prefix
deletion, full settings replacement, OptiScaler INI reset and actual DB
migrations. A separate reader sees the original DB before migration commit.
Keep cache_spill off in that transaction. Failures block destructive actions.
Never schedule copies or take a second copy for combined prefix removal.
Restore is manual. Copies cover games.db, available configuration and the
affected INI on reset. Check metadata.json for reason and checksums. Protect
API keys. Back up saves, prefixes, installations and companions separately.
See cases_recovery.py and [Local recovery](README.md#local-recovery).

**Import and playtime** — playtime.py snapshots totals, last session and
last played into games.db (play_records) on game or History deletion and
game → Utility conversion, in the same transaction. Keep these records
independent of History, prefixes and backups. Never sum cumulative totals.
Match Steam/GOG IDs, Rockstar/Ubisoft registry keys or an exact no-ID
title, path and type. Ask before weak matches. Different known stores
can share counters with consent. Leave settings alone and preserve a higher
Steam total. Block removal if archiving fails. See cases_import_recovery.py.

**Old RDR2 playtime investigation is paused.** The original entry (#252)
predates the archive. Neither checked database contained its total. The
available Btrfs snapshots covered root, not home. Rockstar logs only covered
recent sessions. No exact total was recovered from the saves. Keep the
replacement entry (#265) and Mod Manager counters separate. Revisit only
if the owner wants to resume or an older database becomes available.

**Save recovery** — Empty Save locations mentions available backups
whenever Show backups has results, regardless of which scan finishes first.
For a confirmed Proton/GOG Ludusavi match, Show backups
also lists exact matches from previous IDs, including History, read-only.
Skip live keys and linked sources during recovery. Own linked titles
remain visible but cannot be deleted in the picker. Previous installs prompt
only on overwrite. Recheck the DB prefix
before writing and compare drive_c identity for previous installs.
Ludusavi 0.31.0 passed disposable manual and auto restores and refused
changed destinations. Still check a copy of RDR2 saves (possibly #252)
in a disposable copy of the Rockstar Utility prefix.

**Custom paths backups** (reviewed 29 Dec) — games/<id>/custom/<game name>/
<date time>[ on exit| before restore]/, 100 kept per kind, 10 before restore.
raw_backup compares file contents and makes no new copy when any backup already
holds the same saves. raw_versions moves the old raw/current and raw/previous into
dated folders. The id folder stays: it keeps two games with one name apart.
A path with no files is skipped and reported, it doesn't stop the others ("partial"
pill, "nosaves" when there is nothing at all). Links inside a save folder are
skipped, never followed (Wine links z: to /). A picked path that is itself a link is used.
.nago-paths.json in each backup says where its items came from; NAGO never counts
it as a save. raw_plan matches those places to the save paths of now (_place: the
same Windows path in another prefix is the same place) and lists what stays or is
skipped. Only a name in common: it still restores there, but the prompt says so.
Older backups have no such file and go by name. Restore never runs without a pick,
backs up the current saves first or stops, never deletes newer files, and asks
nothing when nothing would change. Files that didn't change share space between
backups on Btrfs (_copy_shared); live saves are always really copied. Copies filed
under the title alone (gamesaves/manual) are always listed, restore-only.

**Ludusavi restores** (29 Dec) — engine._backup_before copies the saves about to be
replaced into games/<id>/before/ (10 kept), or the restore stops. It names the exact
files in the session config, so they are taken even when the title no longer covers
them, and checks each one is in the result. No copy when a newest backup already has them.
Checked with real Ludusavi 0.31.0: undo, another prefix, brackets in names, the limit.

**Save jobs and quitting** (25 Dec) — Workers and engine functions that write saves
carry `writes_saves`. closeEvent hides NAGO and closes once none is left; opening NAGO
again calls the quit off. _close_and_quit is needed because Qt doesn't end the app when
an already hidden window closes. A restore cut off by a crash leaves
gamesaves/recovery/*/files.json: offer_interrupted_restores asks at the next start.
Ludusavi titles go after `--`. ludusavi_folder_name copies Ludusavi's folder naming;
_safe_name is NAGO's own and must not change, old copies are filed under it.
A saved entry's prefix can't be changed in Edit, so custom paths never need moving there.

**Controller off on exit** (25 Dec) — controllers.py disconnects Bluetooth
controllers over D-Bus when the last Library game closes. Settings, General, off by
default. Owner's rule: controllers only, never another device, never Bluetooth itself.
BlueZ's Icon decides; the kernel's gamepad list only when there is no Icon. Utilities
don't trigger it. The owner's Xbox controller powers off when disconnected.

**Prefix overhaul** — All six stages are implemented on develop.
Use prefix_paths.py for filesystem checks. Keep the runner's WINEPREFIX
separate from wine_data_root(), which finds drive_c inside real pfx folders.
Use resolve_prefix(persist=False) for read-only lookups. Each dropdown or
deletion check gets its own PrefixIndex. Recheck after confirmation.
prefix_install.py exclusively reserves temporary folders. Bound Unicode names
by byte length and retain the ID and unique token. Never move a borrowed tool
prefix or replace an existing destination. Verify journaled moves by device
and inode. Reserve both paths until recovery. A reused temporary name must
never redirect a launch.
Remap installer paths through linked roots. Delay Use Selected cleanup until
the insert commits. Recheck executable and install folder before Use Old.
Keep independent nested prefixes separate from borrowers during deletion.
PrefixStats coalesces shallow directory notifications and ignores superseded
sizes. Keep tool and restore completion signals for deep changes without polling.
Treat partial du results as unavailable. Preserve History pins and ownership.
Known display issue: a hard-linked file shared across prefixes counts once
in a batch but can count again after an individual size refresh.
Keep both folders on conflict unless the user opts into Trash. Never guess
between ID matches. PrefixStats and exit backups use the session path.

Next, test on real Wine and umu with disposable data. Install, cancel and
save, reopen a renamed tool, restore a shared game from History and check
an offline drive. Verify counts and sizes with Steam and external prefixes.

</details>

<details>
<summary>Menus, tool updates and Display settings</summary>

Card menu → Open → Game Log stays available even without a folder or store URL.

General → System tray → Show icons in tray menu defaults on. Saving updates
recent games, Show NAGO and Quit together. Text-only entries omit the icon
gap. The system tray icon itself stays unchanged.

Save locations fits eight whole rows at standard Edit Game height with
Ludusavi installed and bundled Inter. Keep shorter views scrolling inside
the list. Save paths uses FIELD_HEIGHT so switching sources keeps the
backup actions and list in place.

Dark tool tiles and painted game cards share DARK_CARD_BG.
The owner asked for it lighter on 22 Dec: `#242529` on screen, just above the
panel (`#212328`) and still below buttons and disabled fields.

Settings → Tools uses two columns with full-width OptiScaler, ReShade and GOG comet
tiles. Keep action widths fixed. Only opening Tools or selecting an installed
OptiScaler channel triggers automatic release checks, once per 30 days per
tool/channel. tool-updates.json keeps attempts separate from successful
results across restarts. Failed checks retain the last success. Blue Update
requires a confirmed update. Check or right-click Update → Check again to
bypass the cooldown. Winetricks checks compare script contents even when
the version string is unchanged. Fetching a managed copy alongside system
Winetricks is a separate right-click action. See cases_updates.py.
Install only on explicit click, including after a channel change. NW.js stays local.
The GOG comet card is one line and shows only the current step (_show_gog_step):
sign-in link, then paste box, then player name and Sign out. The link opens the
browser and arms clipboard detection for two minutes. Messages use one elided
line under it, full text on hover. Tool rows show only the new version of an update,
with both on hover, and short progress words. cases_settings.py checks they fit:
keep new wording short instead of letting it end in "…". The Settings window must stay 749 px high at
every step (cases_settings.py): the next full row would make it jump by 80.
NAGO skips comet when the saved player name is blank.
Stage 4 skips worker pools for cached Gamescope support and fresh GOG
credentials. Overlap only a due refresh with display setup, never a user
hook. Keep the final credential and port checks. Test real GOG launches
with comet already running, signed out and after expiry. Wine scans match
whole environment keys. Keep store directory listings local to each probe.

Option C is shared by all NAGOChoiceBar selectors, including Settings theme.
Only the selected choice shows an accent check and tint. Reserve its width
to prevent layout shifts. Navigation tabs keep their own icons.
Without NAGO's OptiScaler downloaded, a game starts without it. Tools expose
System Wine but hide Display. DXVK_CONFIG caps now respect d3d9 and dxgi
overrides independently. The owner deferred backup and installer review items.
Display uses cards in place of the shared panel. Restore the panel and margins
on other tabs. Keep OptiPatcher above OptiScaler. A two-line warning replaces
the divider between them without shifting either row. Share extra space
between cards. Reserve two lines for game support and hide the whole
support card when the install folder is missing. Steam groups its extra
Gamescope fields with the top switches to leave room for Launch Options.
Configure opens rt-upscaler model and crop settings.
Reset selects fast and clears crop. Apply stages changes until the game is saved.
Disabling upscaling preserves both settings.

</details>

<details>
<summary>Hardware test plan, launcher evidence and performance measurements</summary>

- Verify monthly checks, restart offline and try Nightly Check/Install. GitHub API access failed
  during development. Only a mocked prerelease listing with a single
  `.7z` asset and SHA-256 digest was tested.
- RDR2 FSR 4 works since 88c0075. Test Insert with OptiScaler v10 Nightly
  and frame generation off (#1372/#1373 upstream). On 0.9.5 the menu hooks
  vulkan-1.dll, which VKD3D-Proton bypasses via winevulkan.dll.
- Stage 3 launch diagnostics use seconds from Play. Check RDR2 and Ubisoft/EA
  in Game Log. Compare timeline updates for helpers, game restarts and API
  detection with the actual menu time. Graphics can appear before sign-in.
  Extra read-only probes back off after 60 s and stop by 240 s. Keep these
  observations separate from termination, HDR and backup decisions.
- [Stage 5 findings](docs/launcher-startup.md) cover five stores. Direct
  launches verified in fixtures. Launch the chosen executable directly using
  the borrowed prefix and runner. Do not prelaunch the Utility.
- **RDR2 hardware trace, 19 Dec, Proton-Wineland and umu 1.4.4.** Runner
  +0.083 s, first executable +2.42 s, Rockstar and game disappearance
  +20.8 s, game returned +38.9 s, last disappearance +147 s, runner exit
  +179.2 s. The first Vulkan event preceded sign-in. Menu time was unmeasured.
  Verify HDR stays on and exit backups wait until the session ends. The
  earlier failure ended tracking while the game ran.
- Automated launcher import tests use `tests/isolated/launcher_fixture.py`.
  Early owner testing looks good. Still verify Rockstar, Ubisoft and Galaxy
  names, chosen executables and launches. In a disposable profile remove a played
  game and reimport it in another prefix. Check counters and save paths.
- Verify Proton caps, independent Overlay toggling and MangoHud pacing with
  rt-upscaler. See [TODO.md](TODO.md) for remaining hardware checks. The owner saw dips on the MangoHud graph
  with its own limiter. No smoothness advantage was established.
- [Startup](docs/performance-startup.md) defers unused badges and placeholders.
  The pooled grid remains experimental. See
  [grid results](docs/performance-grid.md) before changing the live library.
  Step 4 uses library_thumbnails.py for both grids. Keep cache reads off the
  UI thread, retain offscreen disk keys and reject stale batches. Use
  theme.cover_rect for the inner cover size and paint at native resolution.
  Step 5 uses opaque palette painting and interrupts obsolete batches.
  Production burst p95 was 8 ms at 200% offscreen versus 25 ms pooled.
  Check real hover animations and mixed-scale monitor moves. Test fast
  jumps and reversals with detailed covers at 200%. A drag must let Qt see
  the mouse release, or hover sticks to one card. Drag still assumes every
  card exists. The pooled renderer stays in benchmarks.
- [Step 6 idle measurements](docs/performance-phase4.md#step-6--idle-cpu-and-memory)
  showed 31.65 MiB less RSS for 1,000 plain games before interaction.
  Hidden badge ticks fell from 314 to zero in five seconds. Ordinary idle CPU
  stayed below 0.2% of one core. Session polling and backup timing are unchanged.
  Hover widgets and timers are created on first use and retained. Call
  _ensure_hover_controls before direct access. Prefix badge animation
  pauses while hidden. Check tray restore during Run File in Prefix.
  Smooth Scroll reverses from the visible position. Pixel input and scrollbar
  grabs cancel wheel glides. Test the 110 ms OutQuad default on hardware.

</details>

<details>
<summary>Architecture, compatibility and implementation safeguards</summary>

### Architecture and regression checks

Keep the local Python, PyQt6 and SQLite application, Linux integration and
existing behaviour unless the owner approves a change. Preserve visual novel
support and advanced compatibility options. Measure before adding dependencies
or replacing working implementations.

- **UI and storage.** GameDialog owns Qt lifetime and construction order.
  Keep editor workflows in `game_editor/`, persistence in `config.py` and
  editor database operations in `editor_data.py`. Merge only changed config
  keys so background writes survive. Keep saved preferences separate from
  temporary constraints in `game_settings.py`. Exercise Save, Cancel, Revert,
  reopen and restart with missing dependencies and disabled controls.
- **Library and sessions.** Keep filtering and drag order in `library_model.py`.
  Preserve search, category order and hidden cards. Library and Tools each
  own a LaunchController and check each other for shared-prefix users.
  Rebuilding cards must preserve active sessions. In `lifecycle/`, keep
  preparation in controller.py, handoff and exit cleanup in monitor.py,
  API detection in graphics.py, forced stops in termination.py and automatic
  backup hooks in backups.py.
- **Launch contracts.** Share runner selection through `runners.py` across
  prefix tools and `launch_build.py`. Apply switches, global settings and
  per-entry overrides in order in `launch_env.py`. Preserve protected
  variables, quoting, fallback and sandbox visibility. Compare actual commands
  and environments with saved choices. Keep `launch_options.py` shared by
  direct launches and `steam_options.py`.
- **Failure paths.** Test worker cancellation, timeouts, missing runners,
  failed migrations, partial copies and restore collisions. Verify rollback,
  resource cleanup, display and prefix restoration and retry without restarting.
  Distinguish expected Qt teardown from data loss. Catch specific errors,
  log actionable context without secrets and avoid false success messages.
  See the [exception audit](docs/exception-handling-audit.md).
- **Performance.** Preserve deferred startup, incremental card updates,
  asynchronous caches and on-demand polling. Compare cold and warm runs with
  matched profiles, artwork, library sizes and environment. Record memory,
  median and variability against the [baseline](docs/performance-baseline.md).
  Offscreen tests cannot establish real game or display behaviour.

### Feature-specific safeguards

- **Display.** Overlay (Show) precedes MangoHud/Proton. Native games hide
  the selector. No FPS cap replaces Off. Keep the 840 px height, 196 px
  dropdowns and aligned outer edges. Equal thirds clip MangoHud at 644 px.
  Check `cases_opti_source` at both scales.
- **Limiter.** Proton caps DXVK/VKD3D, leaving MangoHud uncapped for the
  overlay. Vulkan/OpenGL get no Proton cap. DX12 has no DXVK HUD. Explicit
  environment limits win, including MangoHud fps_limit with Overlay on.
  Unlimited leaves caps unset. Keep DXVK_FRAME_RATE and DXVK_CONFIG
  maxFrameRate for compatibility with DXVK 3.0, which dropped the variable.
  Preserve explicit DXVK_CONFIG values. They override dxvk.conf.
- **Migration.** NAGO no longer injects DXVK_HUD. For NULL fps_limiter,
  `db._migrate_fps_split` uses `game_settings.legacy_fps_settings` to remove
  the leading generated token only when MangoHud takes over. Old Off (0)
  becomes uncapped MangoHud.
- **rt-upscaler.** Hide the game's HUD, show the upscaler's and keep both
  caps. Force X11/XWayland for capture, including SDL and both Proton flags.
- **OptiScaler.** A plain switch (owner), NAGO's copy only. The owner had Proton's removed on
  23 Dec: don't bring it back. An old `+proton` in optiscaler_dll is ignored on
  purpose. A typed PROTON_USE_OPTISCALER=1 still works and keeps NAGO's out.
  Both Environment variables placeholders show it as the example (owner).
  Stable uses versions/ and Nightly uses nightly/ under tools/optiscaler/.
  Fall back with a warning if only the other channel exists. Keep OptiPatcher
  in `<game>\OptiScaler\plugins` with [Plugins] Path set there.
- **Safety.** Allow symlink ancestors, refuse linked deletion targets and
  compare resolved paths. Infer ownership from slug@id only without a stored
  prefix_path. Owners can delete after a borrower warning. Borrowers need
  the owner gone. Check both library and History for legacy Ludusavi matches.
  The two _prefix_busy helpers intentionally return different results.
  Remove dialog: asks "Remove X from your library?"; one line says all
  switches go to the Trash (backups, shader and comet caches too). Only an
  installation on a drive without a Trash is deleted for good, and its row
  says so. When the Trash refuses a folder that passed every check (Remove
  or Delete Prefix), NAGO asks "Delete Permanently / Keep" instead of
  quietly keeping it (orphans). _rmtree_checked unlocks write-protected
  folders before deleting. An install folder inside another entry's folder
  may go (Trash only). The Wine prefix row always shows, greyed out with the
  reason when refused; an installation inside the prefix locks on when the
  prefix is picked. Sizes report through _SizeRelay: emitting on the
  destroyed dialog segfaulted.
- **Text size.** Nothing below 13px (MIN_TEXT_PX, guarded by
  test_text_floor). Dialog text 15px, titles 18px. See AGENTS.md. When the
  floor makes text clip, shorten the wording (OptiPatcher's description).
- **Hold to confirm.** NAGOHoldButton fills red over 1 s; letting go resets
  it to empty at once (owner's choice, no drain). Used by Remove (only when
  installation, prefix or save backups are on), Delete Prefix, Delete
  Permanently and save backup deletes. Space holds too; autoDefault is off
  so Enter can't skip the hold. _run mutes the animation while setting it
  up: Qt emitted the old end value and a second press deleted instantly.
  _on_finished clicks only while isDown().
- **Launcher import.** Add Game → Import joins the store picker and search.
  Empty search browses one source. Typing scans other detected stores locally
  once per search. Each result carries its source and original index. Switch
  via the cached scan to preserve duplicate titles and Utility identities.
  Clearing search keeps the current source. Only persist automatic source
  changes on acceptance. The picker lists apps then launcher Utilities
  (Galaxy, Ubisoft, Rockstar, EA, Battle.net; Epic left out because its
  games need launcher tokens). launcher_import.py reads system.reg
  directly. Games borrow the Utility's prefix (_prefix_dropdown_choice) and
  its Proton. Galaxy games save as GOG, others as Proton. Exe pick: GOG
  manifest, registry exe, PlayGTAV.exe, then the biggest exe in the
  shallowest folder. If that exe is the game's own launcher ("launcher" in its
  name: LariLauncher, REDprelauncher, SkyrimSELauncher), pick_game_exe swaps
  in the game: _DEFAULT_BUILDS, another manifest game entry, then the biggest
  non-launcher exe. registered_exe keeps older imports marked "In library".
  Save only visible picks. Recheck Utility, prefix,
  drive_c and exe identities before insertion. Keep base GOG IDs. Non-GOG
  Lutris Wine games use Proton. History remaps custom drive_c paths across
  flat/nested prefixes and restores auto-backup for valid configurations.
- **Utility prefix.** Chosen in Add Utility only. Edit shows it read-only on
  purpose, for every Utility: switching orphaned the old folder and left the
  program in the wrong prefix (owner's decision, 22 Dec).
- **Restyle.** Use theme.restyle_app, never app.setStyleSheet directly: it
  pauses gc so a collected dialog can't segfault the widget walk.
- **Windows sessions.** programs.py shares launcher identities. Snapshot
  before spawn in launch.py. Only tracked prefix peers select runinprefix.
  Never start or retain a store client for reuse. Check comet's port before
  refreshing credentials. RDR2 can load Vulkan and disappear while Rockstar
  signs in. Never finish a session while the runner is live. A verified
  game PID may delay cleanup after runner exit. No handoff timers.
  Playtime is separate from the session's end: WindowsSession._game_open runs
  the clock while anything but a known launcher part is up. It is deliberately
  broad, because an unrecognised game must never lose its session. HDR, backups
  and the post-exit command still wait for the runner (owner's decision, 22 Dec:
  HDR must not flip on every game restart). The sign-in's short first copy of
  RDR2 counts: it looks the same as a game that restarts itself later. Retest
  through the main menu and quit. Check HDR, playtime and backup timing.
  Card Force Terminate verifies Wine process identities with pidfds. It and
  Cancel launch act at once, without a question (owner's decision, 26 Dec).
  With no identified game process (launcher or helper left open, exe not
  recognised, no snapshot, failed watch) it kills the runner's group and
  sweeps the prefix when no other entry or pre-launch program uses it.
  Otherwise a prompt names them and offers Stop Everything; never
  refuse outright (frozen game + launcher Utility deadlocked). The sweep
  matches the literal WINEPREFIX, then every alias of the real folder.
  Programs from before Play protect services only while a non-service,
  non-helper one is still up (warm_in): stale services must not.
  _STORE_HANDOFFS spells out stub → game names (PlayGTAV → GTA5.exe or
  GTA5_Enhanced.exe); never derive them from the stub's name.
  awaiting_client only lengthens the leftover-service grace (45 s), and
  ends once a client came and went (cancelled sign-in): protecting
  services forever left the card on Running. Test sign-in, playtime, HDR,
  backups, upscaling and termination beside a second live Utility.
- **Writecopy.** GE-Proton enables writecopy for STORE=ubisoft/ea/battlenet.
  NAGO sets PROTON_USE_WRITECOPY=1 via auto_env instead (STORE feeds umu
  protonfixes, which NAGO only turns on for GOG and Epic games with a fix) when the exe is one of those launchers
  or one is installed in the prefix. User env wins. Valve Proton ignores it.
  Untested on real launchers; check the launch log's writecopy line.
- **Deleted Proton builds.** Edit Game lists an entry's own deleted build
  as Missing. Add Game never does: borrowed values (Settings default,
  launcher Utility, prefix owner) go through starting_proton, which picks
  what a launch would use.
- **Recovery.** Move corrupt dpi-pending.json aside but leave unreadable
  files for retry. Add crash hints only for a unique cause and fix, like
  winedmo → Force GStreamer, and only on a build that has that switch.

Steam FPS limiting currently uses MangoHud. Larger UI modules and optional
Steam launch controls remain future work.

</details>
