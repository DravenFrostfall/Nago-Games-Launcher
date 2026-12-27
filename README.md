# NAGO Launcher

Smooth to use, good looking GUI, light and compact Linux Games-Launcher.

A Linux game launcher for Native, Proton, GOG, Steam, and Visual Novel games, plus Proton-based tools. Built with Python and PyQt6. In active development.

<p align="center"><img src="assets/icons/og2-nago-logo.png" width="200"/></p>

---

## Features

- **Multiple game types** — Native Linux, Proton (via umu-launcher), GOG, and Steam
- **Utilities** — manage Proton-based tools and launchers (mod managers, config tools, storefronts) as first-class entries alongside your games, each with its own Proton options
- **Shared or isolated Wine prefixes** — every game gets its own isolated prefix by default; Utilities can optionally share an existing game's prefix when you add them, instead of creating their own, with a prefix picker that validates the target and de-duplicates against known prefixes
- **Interface scale** — Wine DPI override for Utilities whose interface renders too small, applied only while they run so games sharing the same prefix are unaffected
- **Cover art** — automatic fetching from SteamGridDB and VNDB
- **Import** — import games from Steam, Heroic, and Lutris libraries
- **Extended GOG support** — breadcrumb-based install detection, Heroic and Lutris GOG import
- **Extended Visual Novel support** — Japanese and Western VNs, VNDB cover search
- **AI upscaling** — per-game AI upscale toggle with model selection, powered by [linux-rt-upscaler](https://github.com/baronsmv/linux-rt-upscaler)
- **Per-game Wine prefixes** — each game gets its own isolated prefix
- **Save backups** — [ludusavi](https://github.com/mtkennerly/ludusavi) integration for backup and restore, with a versioned restore picker for choosing between multiple backups
- **In-game upscaler detection** — detects FSR 4, FSR 3.1, FSR 2, DLSS, and XeSS DLLs in game directories
- **Proton management** — auto-detects all installed Proton versions (GE-Proton, CachyOS Proton, Steam Proton, system-installed)
- **umu-launcher integration** — all Proton/GOG games run through umu unconditionally; auto-installs on first run
- **Protonfixes** — GOG and Epic games use your Proton build's own fix when it has one. The switch is in Settings → Wine & Proton. `PROTONFIXES_DISABLE=1` in Environment variables turns it off for one game
- **Per-game fixes** — ntsync and fsync, Wayland, wined3d, wow64, SDL controllers, Vulkan for old DirectX games, and Japanese locale. NAGO checks what your Proton build supports
- **FSR 4 / OptiScaler** — FSR 4 upgrade per game, and NAGO-managed [OptiScaler](https://github.com/optiscaler/OptiScaler): installed and updated from Settings → Tools, placed next to the game's exe only while it runs, so store launchers (Rockstar, EA, Ubisoft) never load it. Loads as a DLL name or as `OptiScaler.asi` through an ASI loader (NAGO's Ultimate ASI Loader, or one a mod already installed), with optional [OptiPatcher](https://github.com/optiscaler/OptiPatcher)
- **MangoHud** — per game, kept off store launcher windows
- **ReShade** — downloaded once from Settings → Tools, turned on per game, and linked next to the game's exe only while it runs. See [ReShade](#reshade)
- **Custom launch options** — pre/post launch commands, environment variable overrides
- **Controller off on exit** — turns off Bluetooth controllers when you close a game (Settings → General, off by default)
- **Categories** — organize your library with custom categories
- **Drag and drop** — reorder game cards by dragging
- **Appearance** — preview Dark, Light, Midnight or Paper with your preferred accent in Settings → General
- **Modern UI** — custom Qt stylesheet, bundled Inter font, Phosphor icon font, custom-styled comboboxes and dropdowns
- Built primarily for **KDE Wayland**, but should work on all desktop environments (more testing needed)
- No direct installer yet

---

## Screenshots

*Library*
<img src="screenshots/library.webp" width="800"/>

*Edit Game, Display tab*
<img src="screenshots/edit-display.webp" width="800"/>

*Edit Game, Save backups tab*
<img src="screenshots/edit-save-backups.webp" width="800"/>

*Settings, General tab*
<img src="screenshots/settings-general.webp" width="800"/>

---

## Requirements

### System packages

| Package | Purpose |
|---|---|
| `python` 3.10+ | Runtime (3.10 and 3.14 are tested) |
| `qt6-wayland` | Native Wayland support (Hyprland, Sway, KDE Wayland, etc.) |

Install on Arch:
```bash
sudo pacman -S python qt6-wayland
```

Install on Fedora:
```bash
sudo dnf install python3 qt6-qtwayland
```

### Python packages

```bash
pip install -r requirements.txt
```

If your system refuses to install packages this way (Arch does), use a virtual
environment and start NAGO with its Python:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python nago.py
```

> If you use a virtual environment, create it with `--system-site-packages` if system Python packages are already installed, to avoid duplicating them.

### Runtime tools (auto-installed on first run)

NAGO will download and install these automatically to `~/.local/share/nago-launcher/tools/`:

- [umu-launcher](https://github.com/Open-Wine-Components/umu-launcher) — Proton/GOG game runner
- [ludusavi](https://github.com/mtkennerly/ludusavi) — save backup and restore
- [winetricks](https://github.com/Winetricks/winetricks) — Wine runtime installer

### Optional tools (installed from Settings → Tools)

Opening **Settings → Tools** checks installed tools for updates at most once
every 30 days per tool. OptiScaler tracks Stable and Nightly separately and
checks the selected channel. Click **Check** anytime, or right-click **Update**
and choose **Check again**. A failed check keeps the last known result.
You choose when to install an update. If you use system
Winetricks, right-click its button to fetch a separate NAGO copy.

- [OptiScaler](https://github.com/optiscaler/OptiScaler) — upscaler swap (DLSS/FSR/XeSS). Its releases are `.7z` archives, so unpacking needs **7-Zip** (`sudo dnf install 7zip` on Fedora, `sudo pacman -S 7zip` on Arch) or `bsdtar`. Install Ultimate ASI Loader and [OptiPatcher](https://github.com/optiscaler/OptiPatcher) separately if needed. Choose Stable or Nightly here and select NAGO or Proton per game in Edit → Display.
- [ReShade](https://reshade.me) — post-processing effects, with the Standard and SweetFX effect packs. See [ReShade](#reshade)
- [comet](https://github.com/imLinguin/comet) — GOG achievements and online features

### Proton

NAGO does not bundle Proton. Install at least one:

- **GE-Proton** (recommended) — [Releases](https://github.com/GloriousEggroll/proton-ge-custom/releases) or AUR: `proton-ge-custom`
- **CachyOS Proton** — `sudo pacman -S proton-cachyos` (CachyOS only)
- **Steam Proton** — installed automatically if Steam is present

---

## Installation

1. Clone or download this repository.
2. Place all files in a directory of your choice, e.g. `~/nago-launcher/`.
3. Make sure the **`nago_launcher/`** and **`assets/`** folders are present alongside `nago.py`. `nago_launcher/` is the app's code; NAGO loads its stylesheet, fonts and icons from `assets/` and will not display correctly without it.
4. Run:

```bash
python nago.py
```

`python -m nago_launcher` also works; both start the same app.

### Folder layout

NAGO resolves its files relative to the folder holding `nago.py` (or from `~/.local/share/nago-launcher/` when installed there). The expected layout is:

```
nago-launcher/
├── nago.py                     # start here
├── add_to_menu.py              # adds NAGO to your application menu
├── requirements.txt            # Python packages NAGO needs
├── nago_launcher/              # the application code (required)
│   ├── app.py                  # startup, main()
│   ├── main_window.py
│   ├── library_page.py         # Library and Utilities grids
│   ├── lifecycle/              # launch, process tracking, playtime and exit cleanup
│   ├── runners.py              # Steam, NW.js, native, UMU and System Wine selection
│   ├── launch_build.py         # command, working directory and wrappers
│   ├── launch_env.py           # switch values, environment overrides and prefix tools
│   ├── game_dialog.py          # Add/Edit dialog entry point
│   ├── game_editor/            # dialog layouts, controls and save handling
│   ├── editor_data.py          # SQLite access for the game editor
│   ├── settings_page.py        # Settings window and save/revert actions
│   ├── settings/               # Settings sections and tool controls
│   └── ...                     # one module per area, each with a one-line summary at the top
└── assets/                     # stylesheet, fonts, icons (required)
    ├── nago-launcher.qss
    ├── Inter-Regular.ttf
    ├── Inter-Medium.ttf
    ├── Phosphor-Bold.ttf
    ├── Phosphor.ttf
    ├── Phosphor-Fill-stars.ttf
    └── icons/
        ├── nago-logo.png
        └── ...
```

The version and build stamp (`VERSION`, `BUILD`) are in `nago_launcher/common.py`.

If a file in `assets/` is missing, the corresponding part of the UI degrades: no `nago-launcher.qss` means an unstyled window, missing Phosphor fonts means blank icons, and missing Inter falls back to the system sans-serif. The app still launches, but it will look broken — keep the folder intact.

### Optional: Add NAGO to your application menu

From NAGO's folder, without `sudo`:

```bash
python3 add_to_menu.py
```

It fills in the right paths and uses the `.venv` environment if you made one.
NAGO then opens without a terminal window. What the terminal used to show is in
Logs → Terminal. Run it again if you move the folder. To undo it, delete
`~/.local/share/applications/nago-launcher.desktop`.

---

## Steam OptiScaler

For a compatible Windows game running through Steam Proton, open **Edit → Display**.
Avoid using DLL mods in games with anti-cheat. Turn OptiScaler **On** to use the
copy from Settings → Tools, with optional OptiPatcher, ASI loading and per-game
INI settings.

Copy the generated line, save the game in NAGO, then paste the line into the
game's **Steam → Properties → General → Launch Options**. Replace the line
when changing launch options. Remove it before moving or
uninstalling NAGO or its Python environment. The line references both paths.

The generated line includes the loader in `WINEDLLOVERRIDES`.
For example, choosing DXGI adds `dxgi=n,b`. If your Environment variables
already specify `dinput8,dsound,d3dcompiler_47=n,b`, the result is
`WINEDLLOVERRIDES="dxgi,dinput8,dsound,d3dcompiler_47=n,b"`. Explicit user
overrides take precedence. ASI Auto previews `dinput8` and checks the actual
game folder at launch. The wrapper adjusts the generated override if it
chooses another loader or skips deployment. Copy the full line, including
the wrapper and its arguments. ReShade's names are added the same way.

Steam runs the wrapper even when the NAGO window is closed. It reads the saved
settings for that game and verifies the App ID, Steam manifest and Proton command.
A direct Windows game executable in a standard Steam library is required.
Recognized launcher programs, ambiguous Unreal bootstrappers, native games,
conflicting files and unverified targets skip managed deployment. Steam still
runs the original command. A sandboxed Steam client must be able to access
NAGO, its Python interpreter, data and game directories.

Moving a Steam game to History and restoring the same App ID preserves its
Steam settings and OptiScaler INI, until you remove it from History too. After a crash, NAGO retries cleanup on startup,
when saving Steam settings, or on the next managed launch. If the library drive
was offline, reconnect it first. You can check the deployment and cleanup
messages in `logs/steam-optiscaler-<appid>.log` under NAGO's data folder.

## ReShade

Install it once in **Settings → Tools**. That downloads the standard and add-on
versions from reshade.me, two effect packs and Microsoft's shader compiler. All
games share them.

Then turn it on in **Edit Game → Game**:

- **Standard** has the effects. Some anti-cheat systems object to it too.
- **Add-on** also loads mods made for ReShade, such as RenoDX. Put those next
  to the game's exe. Single-player games only: anti-cheat can ban you for it.
- **Load as** is the file name the game loads. Auto picks it from what the game
  draws with. Try another name if ReShade doesn't appear.

Press **Home** in the game to open ReShade's menu. NAGO links the files into the
game folder at Play and removes the links after you quit. If another mod already
uses that file name, NAGO leaves it alone. Auto tries the game's other DirectX
name, and if ReShade can't go in, Edit Game says which file is in the way. With
OptiScaler on, OptiScaler loads ReShade.
ReShade works with DirectX 9 to 12 and OpenGL, not with Vulkan games.

Presets and screenshots stay in a folder per game: right-click the game →
**Open → ReShade Folder** (after its first run). Deleting a
game or moving it to History sends that folder to the Trash. To add effects for all games,
right-click ReShade's button in Settings → Tools → **Open effects folder** and
give yours their own subfolder. Updates replace only *Standard effects* and
*SweetFX*.

For a Steam game, copy the generated line into its Launch Options after turning
ReShade on, as described under [Steam OptiScaler](#steam-optiscaler). Changing
the version or the file name later needs only a save in NAGO. An old line still
starts the game normally after you turn ReShade off.

## Companion apps

In **Edit Game → Game**, open **Companion app** to choose a native Linux tool
such as a mod manager or server launcher. Select an imported app from the list
to reuse it immediately, or choose one of the two actions at the top.

- **Link existing application…** runs the original file in place. Recommended
  for mod managers that use hardlinks, which require the mod files and the game
  to share a filesystem. Linking also works for apps with absolute symlinks or
  links outside their folder. Several games can share one copy.
  Selecting a file already in `companions/` links it automatically.
- **Import application folder…** copies the entire folder you select into
  `~/.local/share/nago-launcher/companions/`. Pick the folder containing the
  app's modules and data, then select its startup file (for example, `run.sh`).
  The copy is independent. Changes to the original won't sync. Settings outside
  the folder and system dependencies stay where they are.

Click the selected name to edit it for this game. Hover to see the startup
path. Click **×** and save to remove only this game's shortcut. Imported apps
remain in the dropdown even after removing their last game. If an older import
has no remaining shortcut in the Library or History, use **Link existing
application…** to select its startup file in `companions/` once.

After saving, right-click the game and choose the app below **Launch**.
NAGO starts it independently without tracking playtime. **Open → Companion
Folder** opens its files.
History preserves the shortcut. Removing a game or prefix leaves imported apps
alone. Back up `companions/` separately before deleting NAGO's data directory.

## History

**Move to History** clears a game from the library but keeps its name, playtime,
cover, saves and Wine prefix. Restoring it brings those back. Most other settings
start over. **Remove from History** lets you delete the prefix, save backups
and game folder as well.

## Local recovery

NAGO keeps playtime, last session length and last played in `games.db` even after
you remove a game from the library or History. When reimporting, NAGO asks
before linking an uncertain match.

For manual recovery, look in `~/.local/share/nago-launcher/recovery/` or
`$XDG_DATA_HOME/nago-launcher/recovery/`. NAGO keeps up to ten verified copies
of the database and available configuration. Each folder includes
`metadata.json` with the timestamp, build, reason and file checksums.
Keep these files private because they can contain API keys.

Copies are made before removals, moves to History, prefix deletion, database
migrations and full settings resets. Resetting a game's OptiScaler settings
also saves its INI file. Ordinary play and settings edits have no backup schedule.
If a required copy fails, NAGO stops the operation.

If `config.json` can't be read at startup, NAGO keeps it as `config-damaged-*.json`,
starts with default settings and shows where the latest copy is.

These copies do not include games, prefixes or save files. Use Save backups for
game progress. There is no automatic restore. Keep a separate copy on another
drive for protection against disk failure.

## Notes

- All game data, prefixes, covers, and logs are stored under `~/.local/share/nago-launcher/`
- No hardcoded paths — NAGO respects `XDG_DATA_HOME` and runs from any location
- Tested on Fedora (KDE Wayland) and Arch Linux (Hyprland)

---

## Acknowledgements

- Built with the assistance of [Claude](https://claude.ai) by Anthropic
- Built on [PyQt6](https://www.riverbankcomputing.com/software/pyqt/) (GPL-3.0)

Tools NAGO downloads and runs for you (each from its own official source):

| Tool | What NAGO uses it for | License |
|---|---|---|
| [umu-launcher](https://github.com/Open-Wine-Components/umu-launcher) | Runs Windows games with Proton | GPL-3.0 |
| [Winetricks](https://github.com/Winetricks/winetricks) | Runtimes and fonts for prefixes | LGPL-2.1 |
| [Ludusavi](https://github.com/mtkennerly/ludusavi) | Save backups | MIT |
| [OptiScaler](https://github.com/optiscaler/OptiScaler) | Swaps DLSS, FSR and XeSS | GPL-3.0 |
| [OptiPatcher](https://github.com/optiscaler/OptiPatcher) | OptiScaler plugin | MIT |
| [Ultimate ASI Loader](https://github.com/ThirteenAG/Ultimate-ASI-Loader) | Loads OptiScaler in ASI mode | MIT |
| [ReShade](https://github.com/crosire/reshade) | Effects in games | BSD-3-Clause |
| [SweetFX](https://github.com/CeeJayDK/SweetFX) | Effect pack for ReShade | MIT |
| [comet](https://github.com/imLinguin/comet) | GOG achievements, friends, lobbies | Apache-2.0 |

Tools NAGO works with that you install yourself:

- [NW.js](https://nwjs.io): RPG Maker MV/MZ games without Proton (MIT)
- [linux-rt-upscaler](https://github.com/baronsmv/linux-rt-upscaler): AI upscaling (GPL-3.0)

Bundled with NAGO:

- UI font: [Inter](https://github.com/rsms/inter) by Rasmus Andersson (SIL Open Font License 1.1)
- Icons: [Phosphor Icons](https://github.com/phosphor-icons/core) (MIT License)

---

## License

NAGO is free software, released under the [GNU General Public License v3.0](LICENSE).
Copyright © 2026 DravenFrostfall.

The licenses of the bundled fonts and of every tool above that NAGO can download are
in the [`licenses/`](licenses) folder next to `nago.py`.
