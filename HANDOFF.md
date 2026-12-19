# NAGO handoff

_Last updated 19 Dec 2026 by Codex on `develop`._

Read before each task. Refresh with every change set per [AGENTS.md](AGENTS.md).
Keep unresolved checks from both tools until verified.

## Current state

**Prefix overhaul — Stages 1–3 checkpoint on develop.** Stage 1 hardens
Trash checks. A numeric suffix alone never authorizes deletion. Keep
unverified installer folders and report their paths. Check both path
spellings and normalized Wine processes, but keep kill targets literal.
Stage 2 uses resolve_prefix(persist=False) for save discovery and restore.
Keep the launch path for exit backups even after edits. Use wine_save_root
for drive_c and never substitute a new folder for an offline pin.
Stage 3 reserves .pending/<slug>@tmp-<random> for installers. Keep the
original pin on conflicts. Recover interrupted moves via prefix_moves only
when device and inode match. Never auto-delete pending folders. Verify
Save, Cancel and relaunch with real Wine and umu on a disposable prefix.
Next, sharing, History, external roots and ambiguous recovery (4),
dropdown performance (5) and cleanup (6).

General → System tray → Show icons in tray menu defaults on. Saving updates
recent games, Show NAGO and Quit together. Text-only entries omit the icon
gap. The system tray icon itself stays unchanged.

Save locations fits eight whole rows at standard Edit Game height with
Ludusavi installed and bundled Inter. Keep shorter views scrolling inside
the list. Dark tool tiles and painted game cards share DARK_CARD_BG.
Keep it slightly darker than the panel and lighter than input fields.

Settings → Tools uses two columns with full-width OptiScaler and GOG comet
tiles. Keep action widths fixed. Only opening Tools or selecting an installed
OptiScaler channel triggers automatic release checks, once per 30 days per
tool/channel. tool-updates.json keeps attempts separate from successful
results. Right-click Update to check again. Install only on explicit click,
including after a channel change. NW.js stays local.
The GOG comet header shows the sign-in link only while signed out. It
opens the browser and arms clipboard detection for two minutes.
Hide the idle GOG note once comet is installed. Keep progress and errors
visible. NAGO skips comet when the saved player name is blank.

Option C is shared by all NAGOChoiceBar selectors, including Settings theme.
Only the selected choice shows an accent check and tint. Reserve its width
to prevent layout shifts. Navigation tabs keep their own icons.
System Wine skips Proton's OptiScaler, including the fallback when NAGO's
copy is missing. Keep the saved choice for switching back. Tools expose
System Wine but hide Display. DXVK_CONFIG caps now respect d3d9 and dxgi
overrides independently. The owner deferred backup and installer review items.
Reserve two lines just below the OptiScaler load method for warnings so
Display controls stay stationary. Keep two lines for game support.
Configure opens rt-upscaler model and crop settings.
Reset selects fast and clears crop. Apply stages changes until the game is saved.
Disabling upscaling preserves both settings.

## Next checks on real hardware

- Verify monthly checks, restart offline and try Nightly Check/Install. GitHub API access failed
  during development. Only a mocked prerelease listing with a single
  `.7z` asset and SHA-256 digest was tested.
- RDR2 FSR 4 works since 88c0075. Test Insert with OptiScaler v10 Nightly
  and frame generation off (#1372/#1373 upstream). On 0.9.5 the menu hooks
  vulkan-1.dll, which VKD3D-Proton bypasses via winevulkan.dll.
- Verify Proton caps, independent Overlay toggling and MangoHud pacing with
  rt-upscaler. See [TODO.md](TODO.md) and Phase 1 in [MASTER_PLAN.md](MASTER_PLAN.md)
  for remaining hardware checks. Phase 4 Step 3 is benchmark-only. See
  [grid results](docs/performance-grid.md) before changing the live library.
  Cached covers slow jumps and drag still assumes every card exists.

## Preserve these behaviors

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
- **OptiScaler.** Off/NAGO/Proton uses `+proton` in optiscaler_dll alongside
  `+optipatcher`. The old global setting migrated once. Check the build's
  proton script for PROTON_OPTISCALER_ENV, accepting a folder or script.
  Stable uses versions/ and Nightly uses nightly/ under tools/optiscaler/.
  Fall back with a warning if only the other channel exists. Keep OptiPatcher
  in `<game>\OptiScaler\plugins` with [Plugins] Path set there.
- **Safety.** Allow symlink ancestors, refuse linked deletion targets and
  compare resolved paths. Infer ownership from slug@id only without a stored
  prefix_path. Owners can delete after a borrower warning. Borrowers need
  the owner gone. Check both library and History for legacy Ludusavi matches.
  The two _prefix_busy helpers intentionally return different results.
- **Recovery.** Move corrupt dpi-pending.json aside but leave unreadable
  files for retry. Add crash hints only for a unique cause and fix, like
  winedmo → Force GStreamer on Proton-CachyOS.

Future work includes large UI modules and optional Steam launch controls
(currently MangoHud only, no OptiScaler source selector). See TODO for ideas.
