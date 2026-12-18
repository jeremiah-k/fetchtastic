# Usage Guide

This guide covers how to use Fetchtastic after installation.

## Quick Start

1. **Run setup** (first time only):

   ```bash
   fetchtastic setup
   ```

2. **Download latest releases**:

   ```bash
   fetchtastic download
   ```

3. **Browse repository files**:
   ```bash
   fetchtastic repo browse
   ```

## Commands Overview

```bash
fetchtastic --help
```

Available commands:

- `setup` - Run the setup process
- `download` - Download firmware and client app assets from GitHub releases
- `cache` - Clear cached API data without downloading
- `topic` - Display the current NTFY topic
- `clean` - Remove Fetchtastic configuration, downloads, and cron jobs
- `version` - Display Fetchtastic version
- `help` - Display help information
- `repo` - Interact with the meshtastic.github.io repository

### Download Options

```bash
fetchtastic download --force-download   # Bypass caches and recheck all downloads
fetchtastic download --bootloaders      # Also fetch nRF52 bootloader releases for this run
fetchtastic download --clear-cache      # Clear cached API data and exit without downloading
```

### Cache Management

```bash
fetchtastic cache clear  # Clear cached API data without downloading
```

## Setup Process

The setup process configures Fetchtastic for your needs:

```bash
fetchtastic setup
```

### Configuration Options

**Base Directory**: Where downloads are saved (default: `~/Downloads/Meshtastic`)

**Asset Types**: Choose what to download:

- Firmware
- Client app assets, including APKs and Desktop installers
- Both firmware and client app releases

**Asset Selection**: Choose specific firmware devices, APK variants, or Desktop installers

**Version Management**: How many versions to keep (default: 2)

**Auto-extraction**: Automatically extract specific files from firmware zip archives

**Prereleases**: Download prerelease firmware from meshtastic.github.io

**Notifications**: Set up NTFY push notifications

**Scheduling**: Automatically run downloads on a schedule

**Platform-specific options**:

- **Windows**: Start Menu shortcuts, startup integration
- **Termux**: Wi-Fi only downloads, boot scripts

## Downloading Releases

```bash
fetchtastic download
```

This command:

1. Checks for new firmware and client app releases on GitHub
2. Downloads missing or updated files
3. Extracts firmware files (if configured)
4. Cleans up old versions
5. Sends notifications (if configured)

### What Gets Downloaded

**Firmware**: Latest releases from [meshtastic/firmware](https://github.com/meshtastic/firmware)

- Device-specific firmware files
- Bootloaders (if selected)
- Installation scripts
- Release notes

**Client app assets**: Latest app assets from [meshtastic/Meshtastic-Android](https://github.com/meshtastic/Meshtastic-Android)

- Android APK files
- Desktop installers
- Release notes

## Repository Browser

Browse and download files from the [meshtastic.github.io](https://meshtastic.github.io) repository:

```bash
fetchtastic repo browse
```

### How to Use

1. Navigate through directories using ENTER
2. Use SPACE to select files for download
3. Press ENTER to confirm selection and download
4. Use "[Go back]" to navigate to parent directories
5. Use "[Quit]" to exit

### Downloaded Files Location

Repository files are saved to:

```text
~/Downloads/Meshtastic/firmware/repo-dls/
```

### Cleaning Repository Downloads

```bash
fetchtastic repo clean
```

This removes all files from the repository download directory.

## File Organization

Fetchtastic organizes downloads in a structured way:

```text
~/Downloads/Meshtastic/
├── app/
│   ├── v2.7.14/
│   │   ├── app-fdroid-universal-release.apk
│   │   ├── Meshtastic-2.7.14.dmg
│   │   └── release_notes-v2.7.14.md
│   └── prerelease/ (if enabled)
│       └── v2.7.14-closed.17/
├── firmware/
│   ├── v2.3.2/
│   │   ├── firmware-heltec-v3-2.3.2.xxxxxxxx.bin
│   │   ├── firmware-tbeam-2.3.2.xxxxxxxx.bin
│   │   └── release_notes.md
│   ├── v2.3.1/
│   ├── repo-dls/
│   │   └── firmware/
│   ├── prerelease/ (if enabled)
│   │   └── v2.3.3.abcdef/
│   └── nightlies/ (if enabled)
│       └── 2.8.0.f52e2ea/    # rolling experimental nightly build
├── bootloaders/ (if enabled)
│   ├── 2.6.3/                # verified bootloader UF2 + BLE DFU assets
│   └── latest                 # symlink to the newest tag directory
```

APKs and desktop installers intentionally share `app/<version>/` because they are treated as client app assets from the same release pipeline.

## Notifications

Fetchtastic can send push notifications via NTFY when new files are downloaded.

### Setup NTFY

1. During setup, choose to enable notifications
2. Note the generated topic name
3. Subscribe to notifications:
   - **Mobile**: Install [ntfy app](https://ntfy.sh/app/) and subscribe to your topic
   - **Desktop**: Visit [ntfy.sh](https://ntfy.sh) and subscribe to your topic
   - **Browser**: Bookmark `https://ntfy.sh/your-topic-name`

### View Your Topic

```bash
fetchtastic topic
```

This displays your current NTFY topic name.

## Scheduling

When reconfiguring automation, existing cron entries and Termux boot scripts are retained until their replacements are ready. Choosing no scheduled job, or no startup job on Linux/macOS, explicitly removes that entry; an existing Termux boot script is kept when you decline reconfiguration and replaced in place when you accept. A failed crontab listing is not treated as an empty crontab.

Fetchtastic can run automatically on a schedule.

### Linux/macOS

Uses cron jobs. During setup, you can choose to run daily at 3 AM.

**View cron jobs**:

```bash
crontab -l
```

**Edit cron jobs**:

```bash
crontab -e
```

### Windows

Uses startup shortcuts. During setup, you can choose to run at Windows startup.

**Manual management**:

1. Press `Win + R`, type `shell:startup`, press Enter
2. Add or remove the Fetchtastic shortcut

### Termux

Uses cron jobs and boot scripts.

**Boot scripts**: Run when device starts (requires Termux:Boot)
**Cron jobs**: Run on schedule

## Configuration Management

### Configuration File Location

- **Linux/macOS/Termux**: `~/.config/fetchtastic/fetchtastic.yaml`
- **Windows**: `%LOCALAPPDATA%\fetchtastic\fetchtastic.yaml`

### Editing Configuration

You can manually edit the configuration file or re-run setup:

```bash
fetchtastic setup
```

For settings that are not covered by setup prompts, see the [Configuration Reference](configuration.md).

### Updating Selected Setup Sections

When a configuration already exists, `fetchtastic setup` offers a section menu; cancel with `q`. To jump directly to one or more sections, pass them as options or positional names:

```bash
fetchtastic setup --section firmware --section notifications
fetchtastic setup firmware notifications
```

Available sections are `base`, `app`, `firmware`, `notifications`, `automation`, and `github`. Partial runs preserve settings in sections you did not select; when re-running the firmware or client app section, answer `n` to the asset-selection menu prompt to keep the existing asset patterns without fetching a new list.

## Advanced Usage

### Custom Extraction Patterns

During setup, you can specify patterns for automatic firmware extraction:

Example patterns:

- `rak4631-` - Extract RAK4631 firmware
- `tbeam` - Extract T-Beam firmware
- `device-` - Extract device installation scripts

## Choosing Patterns

When you select assets during setup, Fetchtastic saves simple substring patterns that it uses to filter files for download. Because Meshtastic’s file names vary across devices and variants, choosing the right pattern is the key to getting exactly what you want — no more, no less.

Guidelines:

- Be specific with separators: Include the character that naturally follows the device token in filenames. This reduces accidental matches with similarly named variants.
- Match how releases are named: Most firmware files follow a structure like `firmware-<device><sep><version>...`, where `<sep>` is `-` or `_` depending on the device family.
- Keep patterns short and stable: Use the device token rather than the full filename. Avoid including version numbers or long suffixes.

Examples (what each pattern tends to include):

- `rak4631-`: Matches the base RAK4631 family — e.g., `firmware-rak4631-2.7.6...uf2`, `firmware-rak4631-...ota.zip`. It does not include underscore variants like `rak4631_eink` or `rak4631_eth_gw`.
- `rak4631_`: Targets RAK4631 underscore variants — e.g., `firmware-rak4631_eink-...`, `firmware-rak4631_eth_gw-...`. It does not include the base `rak4631-` files.
- `heltec-v3-`: Focuses on Heltec v3 base images (hyphen form), excluding other Heltec device families unless they share the same token and separator.
- `tbeam-` or `tbeam`: Captures T-Beam files; if you see multiple T-Beam families with underscores in release names, prefer the separator that appears in the filenames you need.

A few real-world tokens you might use:

- `tlora-v2-1-1_6-` for the TLORA V2.1.1_6 line
- `t-deck-` for the T-Deck line
- `meshtasticd_` for desktop packages like `meshtasticd_...deb`
- `mt-` for ESP32 OTA helper binaries (`mt-esp32-ota.bin`, `mt-esp32s3-ota.bin`, `mt-esp32c3-ota.bin`, `mt-esp32c6-ota.bin`)
- `factory_erase` for nRF52 factory erase / recovery UF2 files (`Meshtastic_nRF52_factory_erase_*.uf2`); these are recovery artifacts, not normal firmware update files

Tips:

- If your goal is to download only one device family, prefer the pattern with the exact separator you see in filenames (e.g., `rak4631-` vs `rak4631_`).
- For closely related variants you want together (e.g., `rak4631-` base and `rak4631_eink`), add both patterns during selection.
- Device patterns like `heltec-` automatically match both firmware files (`firmware-heltec-*`) and LittleFS files (`littlefs-heltec-*`) - no need to specify both.
- You can adjust patterns later by re-running `fetchtastic setup` and updating your selections.

### Prerelease Downloads

Enable prerelease downloads to get the latest development firmware from meshtastic.github.io. Firmware repo-prerelease selection admits any active prerelease base strictly newer than the latest stable release, including higher minor versions (for example, a `2.8.x` base when stable is `2.7.x`); bases equal to or older than stable are rejected.

### Firmware Nightly Builds

Separate from prereleases, Fetchtastic can download rolling experimental firmware nightly builds from `https://nightly.meshtastic.org` (a Cloudflare R2 bucket; previously `meshtastic.github.io/firmware-nightly`, which stopped refreshing after `meshtastic/firmware#11719`). The layout is flat at the bucket root (`index.json`, release and per-device manifests, and the published binaries). Each publish replaces the rolling upstream contents. The feature is opt-in (`CHECK_FIRMWARE_NIGHTLIES`, default off) and stores builds under `firmware/nightlies/<build_id>/`.

Selection uses `EXTRACT_PATTERNS` (the same extraction patterns used for prereleases), not the stable archive selection key; the release-level manifest is always included, and matching per-device manifests and published payloads are selected by the extraction patterns and excludes. Debug `.elf` outputs may appear inside per-device manifests but are packaged separately upstream and are not available from the nightly bucket, so Fetchtastic does not select them.

`FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP` (default `1`) controls how many builds are kept, and `NOTIFY_ON_FIRMWARE_NIGHTLIES` (default off) controls NTFY notifications. See the [Configuration Reference](configuration.md) for details.

### nRF52 Bootloader Releases

With `fetchtastic download --bootloaders` (one run) or `CHECK_BOOTLOADERS: true` in the configuration (persistent, default off), Fetchtastic also fetches verified nRF52 bootloader releases from the Meshtastic-maintained nRF52_Bootloader fork for the firmware targets you already selected. Each supported target gets the `update-..._nosd.uf2` update image and the BLE DFU zip in `bootloaders/<tag>/`, alongside `firmware/`, both SHA-256 verified against the manifest.

Retention keeps the tracked current release plus the newest managed releases within the `BOOTLOADER_VERSIONS_TO_KEEP` window (default `1`, minimum `1`), and removes only superseded releases recorded and still verified by Fetchtastic; unrecognized files and directories are preserved. Targets the manifest does not cover are reported and skipped — never guessed.

Fetchtastic downloads bootloaders; it never flashes them, and it never modifies firmware app files.

New downloads use the sibling directory; legacy `firmware/bootloaders/` remains untouched by automatic firmware retention, with no automatic migration. Explicit `fetchtastic clean` still removes the managed firmware tree, but removes only exclusively verified releases from the new `bootloaders/` directory; unrelated or modified files there remain, and unrelated `latest` pointers are preserved. See the [Configuration Reference](configuration.md) for mapping and digest details.

### Snapshot Builds

Fetchtastic can also download rolling client app snapshot builds (debug-keyed Android APKs and unsigned desktop installers, intended for testing only). The channel is opt-in (`CHECK_APP_SNAPSHOTS`, default off), and snapshot assets follow your `SELECTED_APP_ASSETS` selections. A failed snapshot check surfaces as a failed run rather than a silent skip. See the [Configuration Reference](configuration.md) for snapshot configuration and retention details.

### Multiple Asset Types

Firmware and client app retention policies are configured independently during a single `fetchtastic setup` run. Re-run setup only when changing those policies later.

## Getting Help

- Run `fetchtastic help` for command information
- Check the [GitHub repository](https://github.com/jeremiah-k/fetchtastic) for issues and documentation
- Review log files for detailed error information
