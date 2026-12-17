# Handoff

Where the last session left off. **Rewrite this file** (don't append) before
the last push of a work session. Keep it under a page. Commit messages hold
the history; this holds what they don't.

_Last updated: 17 Dec 2026_

## In progress
Nothing half-done. The last feature (Off / MangoHud / Proton FPS limiter,
editable DXVK_HUD, da763cc) is committed and covered by tests.

## Unverified (tests pass, not tried in a real game)
- RDR2 + OptiScaler: works since the OptiPatcher fix (88c0075, confirmed by
  the owner's log: patching successful, DLSS replaced by FSR 4). Open: the
  Insert menu never appears. Not NAGO, not Wayland, not input: OptiScaler
  0.9.5 skips its DX12 menu on Wine and draws it through vulkan-1.dll hooks,
  but VKD3D-Proton loads winevulkan.dll directly, so the hook never fires
  (debug log: no "_device captured"). Upstream calls 0.9 abandoned
  (optiscaler/OptiScaler#1372); the v10 nightly draws the menu on the DX12
  path. Fix for the owner: v10 nightly, or set options in the ini.
- MangoHud with the rt-upscaler: one visible HUD on the upscaled output, FPS
  cap applied to both the game and the upscaler. Took nine commits on
  15 Dec to settle, so confirm it in a real game before changing it again.
- Proton FPS limiter and DXVK frame-time overlay (caf0212, da763cc).
- Everything under "Needs testing on real hardware" in [TODO.md](TODO.md)
  and the open Phase 1 item in [MASTER_PLAN.md](MASTER_PLAN.md).

## Deliberate, don't "fix"
- `launch_build._upscaler_env`: the game's own MangoHud is hidden
  (`no_display`) while the upscaler draws the HUD. Both processes keep their
  FPS limits, even when the MangoHud switch is off. This is on purpose.
- Upscaling forces `PROTON_ENABLE_WAYLAND=0` and `PROTON_USE_WAYLAND=0`.
  Native SDL games get `SDL_VIDEODRIVER=x11` unless the user's environment
  already sets one. The upscaler can capture only X11/XWayland windows.
- `_prefix_busy` exists in both `wine_reg.py` and `optiscaler.py` and they
  differ: `wine_reg` assumes "busy" when unsure (safe fallback), `optiscaler`
  returns a process count. Merge them only if both callers still behave.

- OptiPatcher lives in `<game>\OptiScaler\plugins`, not `<game>\plugins`:
  the ASI loader scans `plugins` itself and 0.9.5 has no guard against loading
  an .asi twice. NAGO points OptiScaler's `[Plugins] Path` at it instead.

## Known debt
- Very large files: `main_window.py` (~2,600 lines), `art_dialogs.py`
  (~2,000), `cards.py`, `library_page.py`, `combos.py` (~1,500 each).
  Candidates for splitting, the way Phase 3 split GameDialog.

## Next up
- Phase 4: compare a virtualized grid prototype with the optimized library
  ([MASTER_PLAN.md](MASTER_PLAN.md)).
- Steam launch options generator has no Off/MangoHud/Proton selector (only
  MangoHud). Add only if capped Steam games need it.
- Feature ideas waiting in [TODO.md](TODO.md): Companions, X11 no-compositor fallback.
