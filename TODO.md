# To do

[Master plan and current phase](MASTER_PLAN.md)

## Companions: Utilities linked to a game
Pick existing Utilities in Edit Game, each set to run either:
- **with the game**: starts alongside it, closed when the game exits
  (Conan Server Launcher, a VN translation tool, a trainer), or
- **before the game**: must finish first, then the game starts
  (Witcher 3 mod manager scripts).

Replaces typing commands into the pre-launch / post-exit fields for these.
Mockup first.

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
- Program scaling (Settings › Wine & Proton): Utility launches, installers
  into a brand-new prefix, System Wine prefixes (Inter fallback), the
  crash-restore at the next start.
