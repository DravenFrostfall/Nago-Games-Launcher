# To do

See [HANDOFF.md](HANDOFF.md) for current decisions and architectural safeguards.

## No-compositor fallback (X11)
On X11 without a compositor (i3, Openbox without picom, Xfce with
compositing off), see-through windows get black boxes: tooltips, menus,
dropdowns, dialogs and the main window's rounded corners.

- Detect once at startup: X11 session and no owner of `_NET_WM_CM_S0`.
- One shared helper replaces the ~25 `WA_TranslucentBackground` calls and
  turns translucency on only when a compositor exists.
- Shadow margins (tooltip, dropdowns, art dialogs) become 0 in fallback mode.
- Main window reuses its existing square, opaque maximized style.
- Test every menu, dropdown, tooltip and dialog on Wayland, X11 with a
  compositor, and bare X11 (Xvfb).

## Needs testing on real hardware
- Restore a Ludusavi snapshot to a disposable replacement prefix and verify
  the save in game. Check Trash behavior on a second drive.
- Launch/exit rewrite: Proton game, HDR, Steam detection, auto-backup +
  post-exit command, Force Terminate, upscaler.
- Proton fixes: SDL controllers with a real gamepad on GE-Proton or CachyOS,
  and Legacy DirectX off in an old game on GE-Proton 11-14 or newer.
- Playtime with a launcher game (RDR2): the Game Log's "Session time" line shows
  how long the game was open and the time since Play. Leave the launcher open
  for a few minutes after quitting. The first number must not grow.
- Import from GOG Galaxy: Baldur's Gate 3, Skyrim SE and Witcher 3 show and
  start the game's exe instead of its launcher.
- ReShade: a DirectX 11 or 12 game and an old DirectX 9 one. Home opens the menu,
  effects compile, and a preset is still there on the next run. Then one game with
  OptiScaler on too, and one through Steam. The Game Log says whether it loaded,
  and the game folder is clean after quitting. Also a game that has its own
  dxgi.dll: Auto should load ReShade as d3d11.dll or d3d12.dll instead.
- Custom paths backups with a real game: old backups show up with their dates,
  Back up twice makes one, playing and quitting adds an On exit one, restore works and
  adds a Before restore one that brings the replaced saves back. The same restore with
  a Ludusavi game. On Btrfs, sudo btrfs
  filesystem du -s on the game's custom folder shows far less than its full size.
- Protonfixes: Play a GOG game with a fix, such as The Witcher 3 on GE-Proton 11-19.
  The Game Log has a "protonfixes" line, and ray tracing and DLSS can be turned on.
  Try it with OptiScaler and ReShade on too: that fix hides Wine from the game, and
  OptiScaler also looks for Wine. The first start's install isn't in the playtime.
- Controller off on exit on: the Xbox controller switches off when a game closes and
  Bluetooth stays on. The Session log has a "[controllers]" line either way.
- Quit NAGO right after closing a game with a big save folder and Back up on exit on:
  the window goes away, the backup is there at the next start. Then Quit from the tray
  icon with the window hidden: no NAGO process stays behind.
- Two monitors on KDE Wayland, NAGO on the second one: launch errors, Settings,
  Add/Edit Game, menus, tooltips and file pickers all open on NAGO's monitor.
- Run `python3 add_to_menu.py` on Fedora KDE: NAGO opens from the menu with its
  icon, no terminal window, and the bouncing cursor stops.
- Quit NAGO while a GOG game with comet runs (achievements arrive) and while
  an HDR game runs (the monitor returns to SDR once the game closes).
- Launch a Steam game that processes shaders for over 90 seconds and check
  that playtime still counts.
- Program scaling (Settings › Wine & Proton): Utility launches, installers
  into a brand-new prefix, System Wine prefixes (Inter fallback), the
  crash-restore at the next start.
- [ ] Remove a game from History with its prefix and save backups switched on:
      check that both land in the KDE Trash.
- [ ] Artwork with the real SteamGridDB: search "Fate/stay night", pick art in Edit
  and press Save at once, then pick two covers quickly by right-click. The last
  one should stay. Try a transparent PNG as a hero and a large render as a cover.
- [ ] Log out of KDE with NAGO in the tray and a game running, then check that
  its playtime was saved.
- [ ] Quit NAGO while a real installer runs from Run File in Prefix: it should finish.
- [ ] Quit after a GOG game with comet, open NAGO again at once and start a GOG
  game: NAGO opens, and achievements still work.
- [ ] With NAGO behind another window or in the tray, start it from the KDE menu:
  it should come to the front.

## Launch and display measurements

- [ ] Profile real UMU, Proton and Wine launches. Separate NAGO preparation,
  runtime updates, prefix initialization, runner startup and time to the menu.
  Collect three RDR2 Play-to-menu timings and compare them with the
  [launcher trace](docs/launcher-startup.md). Check that HDR and playtime
  survive Rockstar sign-in and exit backups wait for the session to end.
- [ ] Check scrolling, hover animation, sharp artwork at 200%, mixed-scale
  monitor transitions and tray restore during a long KDE Wayland session.
- [ ] Keep the [pooled grid](docs/performance-grid.md) experimental. Before
  considering rollout, resolve its scrolling cost and test live selection,
  drag ordering and launch targeting against the production grid.

## Theme ideas

Shown to the owner as mockups on 22 Dec, not approved yet. Colours are
background, sidebar, card, button.

- Black (OLED): `#000000`, `#0c0c0d`, `#17171a`, `#26262a`
- Espresso (warm dark): `#181411`, `#221d19`, `#2d2621`, `#433930`
- Studio Grey (neutral): `#2a2a2a`, `#313131`, `#3a3a3a`, `#444444`

More than four themes need preview tiles instead of the text bar.

## Future features

Add features incrementally with regression coverage for affected components.
Keep the basic launch flow simple and advanced options discoverable.

- [ ] A game that used Proton's OptiScaler: it should now load NAGO's copy under
  the same name. For Steam, paste the new line first.
- [ ] Switch a game from Vulkan to DirectX in its own settings with ReShade on
  Auto: ReShade should show on the very next launch, and Vulkan should still run.
- [ ] ReShade for Vulkan games. Owner parked it on 22 Dec. Do it only after
  ReShade has worked in a normal DirectX game. Not tested, from Proton's and
  ReShade's source and other people's reports:
  - ReShade is a Vulkan layer (`ReShade64.json` in its setup file). Proton's own
    `vulkan-1.dll` ignores layers. The official Windows one (Khronos loader)
    reads them and finds Wine's driver through `winevulkan.json`.
  - At Play: link the official `vulkan-1.dll` next to the exe with
    `vulkan-1=n`, and register the manifest in the prefix under
    `HKLM\Software\Khronos\Vulkan\ImplicitLayers` (32-bit: `Wow6432Node`).
    HKCU and `VK_ADD_IMPLICIT_LAYER_PATH` are reported not to work, because
    Wine programs run elevated. The entry does nothing without that DLL.
  - Find an official download for the DLL first. LunarG's Vulkan Runtime is
    the likely one, not checked. No random DLL sites.
  - Add "Vulkan" to "Load as", and let Auto pick it once the game was seen
    using Vulkan. No new row, so no window changes size.
  - Check a `vulkan-1.dll` the game ships itself, OptiScaler on too, and Steam.
