# Store launcher startup investigation

## Decision

Keep the selected executable, prefix, Proton build and launch arguments.
An imported game borrows its Utility's prefix and runner. NAGO does not first
start that Utility and wait for it. A game or its starter can still open the
store client. Starting the client separately would add a second launch path.

**Tried and removed, 22 Dec:** opening the launcher together with NAGO. The
owner found the start much faster with the launcher already open. But RDR2
closes during sign-in and the launcher starts it again, so the copy you play
should inherit the launcher's environment, not the game's (HDR, overlay, FPS
limit, OptiScaler, fixes). This follows from how processes inherit and was not
measured. Giving the launcher one game's environment would leak it into other
games started from it. The runner has also ended by then, so NAGO can't tell
the restart from quitting. Opening the launcher Utility by hand before Play
has the same limits.

## Rockstar evidence

Two RDR2 logs used umu 1.4.4 and GE-Proton11-19. Both commands targeted
`RDR2.exe`. The table shows elapsed time from Play. The MangoHud times are
approximate because the launch log timestamps the initial click to whole
seconds. The two runs had different overlay settings and OptiScaler builds.

| Observation | Run A | Run B |
|---|---:|---:|
| NAGO started the runner | 88.3 ms | 91.3 ms |
| First executable sighting | 2.15 s | 2.42 s |
| First MangoHud message for Launcher.exe | ~21 s | ~21 s |
| First MangoHud message for SocialClubHelper.exe | ~26 s | ~26 s |
| Main menu | unmeasured | unmeasured |

The roughly 19 seconds between executable detection and the Launcher.exe
message need investigation. MangoHud reports overlay filtering, which can
happen well after process creation. These logs cannot split that interval
between game initialization, launcher startup and sign-in. Both logs also
show another Social Club message about 120 seconds after the first. Repeated
messages alone cannot establish a timeout or a startup delay.

Both runs skipped the runtime update and ProtonFixes execution. The game
folder name check reported under 0.01 s. The drive-parent warning comes from
[GE-Proton's Steam library check](https://github.com/GloriousEggroll/proton-ge-custom/blob/GE-Proton11-19/proton#L485-L509).
When a mount is not a suitable steamapps directory, the function immediately
returns the original path. Keep external drive sharing intact.

## Store-specific findings

| Store | Current route | What to check on hardware |
|---|---|---|
| Rockstar | Direct RDR2.exe. GTA V can require PlayGTAV.exe. | Compare the first client sighting, Social Club, any game restart and the menu. Preserve the starter when required. |
| Ubisoft | Install keys supply the folder. NAGO picks the executable in it. | Verify the selected file against the game's shortcut. Separate Connect startup from web helpers and game restart. |
| EA | Generic uninstall registry fallback. | Verify the registered executable is a working starter. Separate Link2EA, EA Desktop and background service activity. |
| GOG | Primary manifest task or registry executable when available. Comet is optional. | Compare the logged comet wait with time to menu. Only compare with comet disabled on a title that works without its online features. |
| Battle.net | Generic uninstall registry fallback. | Check starter versus game executable and distinguish the client from its Agent updater. |

See [the launch-plan regression](../tests/test_launcher_import.py). It uses
synthetic installations, including generic uninstall entries for EA and
Battle.net. It cannot verify authentication, product-specific arguments or
the actual store clients.

## Why avoid automatic switches

- [umu 1.4.4](https://github.com/Open-Wine-Components/umu-launcher/blob/1.4.4/umu/umu_run.py#L230-L279)
  defaults to `waitforexitandrun`. [GE-Proton](https://github.com/GloriousEggroll/proton-ge-custom/blob/GE-Proton11-19/proton#L3246-L3262)
  waits for wineserver before starting the target with that verb. Investigate
  existing prefix users if the *first executable* takes unusually long.
  This initial wait cannot explain the later gap in these two RDR2 runs.
  Preserve the tracked-peer exception. Never infer a safe runner match
  from an external client alone.
- [GE-Proton's store rules](https://github.com/GloriousEggroll/proton-ge-custom/blob/GE-Proton11-19/proton#L1917-L1929)
  enable write-copy emulation for `ea`, `ubisoft` and `battlenet`.
  Inferring STORE from an installed client could affect unrelated games in a
  shared prefix. There is no measured startup benefit here.
- Leave launcher session reuse deferred. A process disappearing or loading
  Vulkan during login must never trigger backups, terminate a program or
  restore HDR.

## Next measurement

Use the build containing Stage 3 timeline updates. With the same prefix,
runner, mods and settings, time three ordinary launches from Play to the
first interactive menu. Record whether the client was already running and
keep first-run updates separate. Save each Game Log before the next Play.
Compare the median and range, including the first executable, first store
client, any restarted game and menu times. Check tracking and HDR through
the menu and verify a single backup after exit. Only test one change at a
time once these measurements identify a repeatable delay.
