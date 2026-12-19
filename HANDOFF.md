# Handoff

Where the last session left off. **Rewrite this file** (don't append) before
the last push of a work session. Keep it under a page. Commit messages hold
the history; this holds what they don't.

_Last updated: 17 Dec 2026_

## In progress
Nothing half-done. Last feature: OptiScaler per game (Edit → Display:
Off / NAGO / Proton) and a Stable / Nightly channel in Settings → Tools.
Committed with tests.

## Unverified (tests pass, not tried for real)
- **Nightly download.** This session couldn't reach GitHub's API for
  `optiscaler/OptiScaler-nightly`, so `_latest_release("nightly")` is tested
  against a mocked listing shaped like GitHub's (pre-releases, one `.7z` each,
  e.g. `OptiScaler_v10.0.0-pre1_20261217_ce7aba6e.7z`, sha256 digest). First
  real Check/Install on Nightly is the real test.
- RDR2 + OptiScaler: FSR 4 works since 88c0075. The Insert menu never
  appears on 0.9.5: on Wine it draws the DX12 menu through vulkan-1.dll hooks,
  which VKD3D-Proton bypasses (loads winevulkan.dll). v10 nightly draws it on
  the DX12 path (optiscaler/OptiScaler#1372, #1373: works with FG off). The
  owner wants to try it via the new Nightly channel.
- MangoHud with the rt-upscaler (nine commits on 15 Dec to settle), the
  Proton FPS limiter (caf0212, da763cc), and everything under "Needs testing
  on real hardware" in [TODO.md](TODO.md) / Phase 1 in [MASTER_PLAN.md](MASTER_PLAN.md).

## Deliberate, don't "fix"
- OptiScaler per game lives in the existing `optiscaler_dll` column as a
  `+proton` flag (like `+optipatcher`), not a new column: no schema change in
  `games` or `playtime_archive`. `db.init_db` moved games over once from the
  retired global `optiscaler_manager` setting.
- Stable stays in `tools/optiscaler/versions/` (its folder before nightlies
  existed); nightly is in `tools/optiscaler/nightly/`. One copy each. A game
  set to NAGO uses the chosen channel, else the other one if only that is
  downloaded (launch log warns).
- Proton's OptiScaler support is read from the build's own `proton` script
  (does it mention `PROTON_OPTISCALER_ENV`?), not a list of build names.
  The launch sets that same constant, so a rename upstream shows up as
  "not supported" instead of OptiScaler silently not loading. It takes the
  build folder or the `proton` script itself: the Proton picker stores the
  script's path, and the first version only took folders, so the warning
  never showed.
- `NAGOChoiceBar.match()` links the Frame limiter and OptiScaler selectors segment
  for segment. Not equal thirds: in the 644 px dialog those clip "MangoHud".
  `cases_opti_source` checks the pixels at both test scales.
- `launch_build._upscaler_env` hides the game's own MangoHud while the
  upscaler draws the HUD; both keep the FPS cap.
- Upscaling forces `PROTON_ENABLE_WAYLAND=0`/`PROTON_USE_WAYLAND=0` and
  `SDL_VIDEODRIVER=x11`: the upscaler captures only X11/XWayland windows.
- `_prefix_busy` in `wine_reg.py` and `optiscaler.py` differ on purpose
  (safe "busy" fallback vs a process count).
- OptiPatcher lives in `<game>\OptiScaler\plugins` with `[Plugins] Path`
  pointed at it (v10 reads the same keys).

- Proton FPS limiter: a DXVK_FRAME_RATE / VKD3D_FRAME_RATE you typed (entry
  or global env) beats the Frame limit dropdown, like MANGOHUD=0 does.
  Unlimited sets neither: =0 would lift DXVK's own per-game caps.
  DXVK 3.0 removed DXVK_FRAME_RATE, so the cap also goes into DXVK_CONFIG
  (dxgi./d3d9.maxFrameRate, read since 2.3). Both are set on purpose: no
  version sniffing. A maxFrameRate already in your DXVK_CONFIG wins. DXVK
  reads DXVK_CONFIG after dxvk.conf, so it beats a cap in a game's dxvk.conf.
  Proton mode does nothing for Vulkan/OpenGL games, and DX12 gets no HUD.
- Frame limiter (MangoHud | Proton: fps_limiter) and the Overlay switch
  (MangoHud's overlay: fps_overlay) are separate. No Off segment: "No FPS
  cap" in the dropdown is off; one build had Off (fps_limiter 0), and
  startup turns those rows into MangoHud with no cap. Only one limiter ever
  runs: with Proton capping, MangoHud loads uncapped (a MangoHud.conf
  fps_limit list starts at 0). A MANGOHUD_CONFIG fps_limit you typed skips
  the Proton cap while the HUD is on. NAGO no longer writes DXVK_HUD; type
  it yourself. Rows saved before the split have fps_limiter NULL and are
  converted at startup by db._migrate_fps_split using
  game_settings.legacy_fps_settings (NAGO's front-of-field DXVK_HUD token
  is removed only where MangoHud takes over; without MangoHud it is kept).
  Layout: Overlay "Show" switch then bar (switch first, owner's call) share a row
  and together span OptiScaler's selector (outer edges and dropdown column line up, inner dividers don't).
  The switch is captioned "Overlay" and labelled "Show" so every control on
  the row has a title. Dropdown column (edit.py _V2_COMBO_W) is 196 px. Native entries hide the bar (MangoHud is the only limiter).
  Dialog height stays 840.
- Removal safety: links ABOVE a folder are fine (~/Games on another drive),
  the folder itself being a link is not. Ownership checks compare resolved
  paths. A '<slug>@<id>' name marks an entry's prefix only when the entry
  stores no prefix_path (the Two Prefixes "Use Old" case needs that).
  Remove dialog: an install folder INSIDE another entry's folder (a mod
  manager in its own subfolder of the game) may be deleted, Trash only; it
  still may not hold that entry's exe or prefix. The Wine prefix row always
  shows for Proton/GOG, greyed out with the reason when refused (it used to
  vanish silently). Refusal there is still strict: a shared prefix is kept
  (the Delete Prefix tool handles owner/borrower).
- Delete Prefix (prefix_delete_plan): the entry that created a prefix can
  delete it even when others borrow it; the confirmation names them. A
  borrower is told which entry owns it, or may delete it once that owner is
  gone. Owner and borrower used to block each other. Refusals name the check
  that stopped them (_prefix_refusal).
- Old shared backup roots (legacy): deleting there is allowed when no other
  entry or History record matches the same Ludusavi title (saves_ui
  legacy_title_users); otherwise the message names who does.
- crash_hints.py: known crash lines in a game's log, checked on exit, each
  with the setting that fixes it (status bar, amber). First: winedmo
  "unimplemented function" on Proton-CachyOS → Force GStreamer (fixed RDR2
  after a switch from GE-Proton, confirmed by the owner). Add a hint only for
  a line with one cause and one fix.
- A corrupt dpi-pending.json is moved aside as `.bad-<time>` and a new record
  started; an unreadable one (OSError) is left alone for the next try.

## Known debt
- Very large files: `main_window.py` (~2,600 lines), `art_dialogs.py`
  (~2,000), `cards.py`, `library_page.py`, `combos.py` (~1,500 each).

## Next up
- Phase 4: virtualized grid prototype ([MASTER_PLAN.md](MASTER_PLAN.md)).
- Steam launch options: no Frame limiter selector (MangoHud only), and no
  OptiScaler source choice. Add only if needed.
- Ideas in [TODO.md](TODO.md): Companions, X11 no-compositor fallback.
