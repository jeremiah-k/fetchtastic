# Configuration Reference

Fetchtastic stores configuration in YAML. Re-run `fetchtastic setup` for guided changes, or edit the file directly when you need an advanced option that setup does not prompt for.

Configuration file locations:

- Linux, macOS, and Termux: `~/.config/fetchtastic/fetchtastic.yaml`
- Windows: `%LOCALAPPDATA%\fetchtastic\fetchtastic.yaml`

Boolean values accept normal YAML booleans and common strings such as `true`, `false`, `yes`, `no`, `1`, and `0`.

## Common Options

| Key                      | Default            | Description                                                                                                                                                                                                            |
| ------------------------ | ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DOWNLOAD_DIR`           | platform-dependent | Base directory for all downloaded files. Primary default is `~/Downloads/Meshtastic`; Termux uses `~/storage/downloads/Meshtastic`; fallback paths include `~/Download/Meshtastic` or `~/Meshtastic` when needed.      |
| `GITHUB_TOKEN`           | unset              | Optional GitHub token. Helps avoid unauthenticated API rate limits.                                                                                                                                                    |
| `ALLOW_ENV_TOKEN`        | unset              | Allows token lookup from environment-driven flows when supported by the caller.                                                                                                                                        |
| `LOG_LEVEL`              | `INFO`             | Log verbosity. Can also be overridden with `FETCHTASTIC_LOG_LEVEL`.                                                                                                                                                    |
| `CREATE_LATEST_SYMLINKS` | `true`             | Creates best-effort `latest` symlinks for completed firmware, repo-prerelease firmware, stable client app releases, and client app prereleases. Client app prerelease pointers are written as `app/prerelease/latest`. |
| `WIFI_ONLY`              | platform-dependent | On Termux, skip downloads unless connected to Wi-Fi.                                                                                                                                                                   |
| `DEVICE_HARDWARE_API`    | unset              | Optional override for device hardware metadata lookups.                                                                                                                                                                |

`latest` symlinks are convenience pointers only. If the platform or filesystem cannot create or update them safely, downloads still continue.

## Client App Downloads

Client app assets include Android APKs and desktop installers from the Meshtastic Android release feed. They are stored together under `app/<version>/`. One release check, version history, retention policy, and download report cover every selected installer format. Platform and architecture labels only help choose the files to download.

Legacy `SAVE_APKS`/`SAVE_DESKTOP_APP`, asset-selection lists, retention counts, and prerelease flags are read during migration. Their selections are combined, the larger retention count is preserved, and an enabled prerelease flag enables the shared channel. Explicit `SAVE_CLIENT_APPS`, `SELECTED_APP_ASSETS`, `APP_VERSIONS_TO_KEEP`, and `CHECK_APP_PRERELEASES` take precedence, including explicit false or empty values. Setup saves only the shared client app keys. Existing `apks/`, `app/android/`, and `app/desktop/` downloads are migrated into the shared app tree without overwriting different files.

| Key                             | Default      | Description                                                                                         |
| ------------------------------- | ------------ | --------------------------------------------------------------------------------------------------- |
| `SAVE_CLIENT_APPS`              | setup choice | Enables unified client app downloads.                                                               |
| `SELECTED_APP_ASSETS`           | setup choice | Preferred selection list for APKs and desktop installers. Supports exact names and patterns.        |
| `APP_VERSIONS_TO_KEEP`          | `2`          | Number of stable client app releases to retain.                                                     |
| `CHECK_APP_PRERELEASES`         | `true`       | Enables client app prerelease processing when client app downloads are enabled.                     |
| `CHECK_APP_SNAPSHOTS`           | `false`      | Opt-in for client app snapshots: debug-keyed APKs and unsigned desktop installers.                  |
| `APP_SNAPSHOT_VERSIONS_TO_KEEP` | `1`          | Number of snapshot build directories to retain.                                                     |
| `NOTIFY_ON_SNAPSHOTS`           | `false`      | Include snapshot versionCodes in NTFY notifications. Does not affect local logs or download counts. |

### Snapshot Debug Builds

When `CHECK_APP_SNAPSHOTS` is enabled, Fetchtastic downloads rolling client app snapshot builds. These include Android APKs signed with a debug key and unsigned desktop installers, intended for testing only. Snapshot assets are stored under `app/snapshots/<YYYYMMDD-HHMMSS>-<versionCode>/` (timestamp-prefixed for chronological visibility). Plain `<versionCode>/` directories from older versions are also supported.

**Accumulation and cleanup:** Multiple snapshot builds accumulate across commits. Old snapshots are pruned only when a new stable release or channel prerelease ships (not on every snapshot download). `APP_SNAPSHOT_VERSIONS_TO_KEEP` (default 1, minimum 1 when snapshots are enabled) controls how many snapshot directories are retained when cleanup runs.

**Failure handling:** A failed snapshot check marks the whole download run as failed and suppresses the up-to-date summary and the new-release notification for that run. This covers transport errors, invalid or mixed-build payloads, and snapshot-tracking write failures. The snapshot channel is still checked when the ordinary client app release feed returns no releases. When a timestamped directory and a legacy plain directory share a versionCode, retention keeps the timestamped directory.

**Notifications:** `NOTIFY_ON_SNAPSHOTS` (default `false`) controls whether snapshot downloads trigger NTFY notifications. When disabled, snapshot downloads are still logged locally and counted in download summaries, but no push notification is sent.

**Asset selection:** Stable APK and snapshot assets are matched semantically against `SELECTED_APP_ASSETS` patterns. A stable-release selection like `app-fdroid-universal-release.apk` selects the corresponding stable or snapshot asset for that flavor and ABI. Wildcard patterns like `*fdroid*.apk` select all ABIs for that flavor. Explicit universal patterns select only the universal asset, while explicit ABI patterns select only that ABI. When a selected ABI is not published in a release but a universal asset for the same flavor is, the universal asset is selected with a warning. Legacy generic F-Droid patterns such as `app-fdroid-release.apk` and `fdroidRelease.apk` select all ABIs for the flavor. When no selected asset matches and no universal fallback exists, unmatched selection patterns are reported with the release's available assets and the release is not eligible as the latest update. Legacy generic names like `meshtastic.apk` map to Google universal. See the table below for examples.

**Flavor naming:** Upstream Meshtastic-Android renamed its store-less flavor from `fdroid` to `foss`. Releases through v2.8.5 ship `fdroid`-named assets; v2.8.6 and later, and the rolling snapshots, ship `foss`-named assets (`androidApp-foss-universal-debug-<vc>.apk`). `fdroid` selections act as a legacy alias: they keep matching `fdroid`-named assets and also select the corresponding `foss`-named assets, and `foss` selections work the same way in reverse. Google selections are unaffected. The same alias applies to `EXCLUDE_PATTERNS`, so excluding one flavor spelling also excludes the other. Stable desktop installer matching is unchanged.

| Configured pattern                   | Snapshot assets selected                             |
| ------------------------------------ | ---------------------------------------------------- |
| `app-fdroid-universal-release.apk`   | F-Droid universal only                               |
| `app-fdroid-arm64-v8a-release.apk`   | F-Droid arm64-v8a only                               |
| `app-foss-universal-release.apk`     | Same selection as the fdroid universal pattern       |
| `app-google-release.apk`             | Google universal only                                |
| `*fdroid*.apk`                       | All F-Droid ABIs (universal, arm64-v8a, armeabi-v7a) |
| `*foss*.apk`                         | Same selection as the fdroid wildcard                |
| `*google*.apk`                       | All Google ABIs                                      |
| `*.apk`                              | All six snapshot APKs                                |
| `*`                                  | All snapshot APKs and desktop installers             |
| `meshtastic.dmg`                     | The stamped macOS snapshot installer                 |
| `meshtastic_desktop-x86_64.appimage` | The x86_64 snapshot AppImage                         |
| `meshtastic.apk` (legacy)            | Google universal                                     |

Desktop snapshot installers use the same selections as stable releases. The upstream `-<versionCode>` suffix and AppImage `snapshot` version token are removed for matching; architecture and package type remain part of the selection. A partially uploaded release can be retried to fetch selected assets as they become available. Mixed versionCodes across APKs and desktop installers are rejected.

**Exclusions:** `EXCLUDE_PATTERNS` applies to snapshot assets. Note that `*debug*` in exclusion patterns will block all snapshot APKs since every snapshot filename contains "debug." A warning is logged when all otherwise-selected snapshot assets are removed by exclusions.

Legacy keys are still accepted and normalized:

- `SAVE_APKS`
- `SAVE_DESKTOP_APP`
- `SELECTED_APK_ASSETS`
- `SELECTED_DESKTOP_ASSETS`
- `SELECTED_DESKTOP_PLATFORMS`
- `ANDROID_VERSIONS_TO_KEEP`
- `DESKTOP_VERSIONS_TO_KEEP`
- `CHECK_APK_PRERELEASES`
- `CHECK_ANDROID_PRERELEASES`
- `CHECK_DESKTOP_PRERELEASES`

Use `SELECTED_APP_ASSETS` for new configs. It is the authoritative client app selection key when present.

## Firmware Downloads

| Key                                   | Default      | Description                                                                                                                                                                                      |
| ------------------------------------- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `SAVE_FIRMWARE`                       | setup choice | Enables firmware release downloads.                                                                                                                                                              |
| `SELECTED_FIRMWARE_ASSETS`            | setup choice | Firmware asset patterns to download, such as device names or board identifiers.                                                                                                                  |
| `FIRMWARE_VERSIONS_TO_KEEP`           | `2`          | Number of stable firmware releases to retain.                                                                                                                                                    |
| `KEEP_LAST_BETA`                      | `false`      | Retain the newest beta release in addition to the stable retention window.                                                                                                                       |
| `FILTER_REVOKED_RELEASES`             | `true`       | Excludes revoked firmware releases from normal selection and latest eligibility.                                                                                                                 |
| `ADD_CHANNEL_SUFFIXES_TO_DIRECTORIES` | `true`       | Adds channel suffixes such as `-beta` or `-rc` to firmware directory names where needed.                                                                                                         |
| `PRESERVE_LEGACY_FIRMWARE_BASE_DIRS`  | `true`       | Keeps legacy firmware base directories during cleanup when channel-suffixed storage is used.                                                                                                     |
| `CHECK_FIRMWARE_NIGHTLIES`            | `false`      | Opt-in for rolling experimental firmware nightly builds. Disabled unless explicitly enabled.                                                                                                     |
| `FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP`   | `1`          | Number of nightly build directories to retain when nightlies are enabled. Minimum 1.                                                                                                             |
| `NOTIFY_ON_FIRMWARE_NIGHTLIES`        | `false`      | Include firmware nightly builds in NTFY notifications. Does not affect local logs or counts.                                                                                                     |
| `CHECK_BOOTLOADERS`                   | `false`      | Opt-in for nRF52 bootloader releases for the selected firmware targets. Disabled unless explicitly enabled in configuration, by `fetchtastic setup`, or by `fetchtastic download --bootloaders`. |
| `BOOTLOADER_VERSIONS_TO_KEEP`         | `1`          | Number of bootloader release directories to retain when bootloader checks are enabled. Minimum 1; the tracked current release is always kept.                                                    |
| `NOTIFY_ON_BOOTLOADERS`               | `false`      | Include bootloader release tags in NTFY notifications. Does not affect local logs or counts.                                                                                                     |

### Stable release asset selection

Stable firmware releases publish one ZIP archive per architecture (for example `firmware-nrf52840-2.7.26.54e0d8d.zip`); the individual board images live inside those archives. Legacy `SELECTED_FIRMWARE_ASSETS` entries that name a board (`rak4631`, `tbeam`, `t1000-e-`, or setup-era patterns like `firmware-rak4631.zip`) are additionally matched against the architecture archives that carry the board: Fetchtastic resolves the board name to its architecture through the Meshtastic device-hardware API (cached, with an offline fallback table for common boards) and also selects the matching `firmware-<architecture>` archive, bounded to that exact architecture (an `esp32` board never selects `esp32s3` archives). The original patterns are kept, so existing matches still work; family selections that span architectures select every matching architecture archive; wildcard patterns are never expanded; and `EXCLUDE_PATTERNS` still apply. Board names also keep resolving for the nRF52 bootloader target mapping, which is unchanged.

A selected pattern that still matches zero release assets — a board that no longer exists upstream, or an architecture no archive was published for — is reported as an explicit warning naming the pattern, its resolved architecture, and the architecture archives the release actually publishes, even when other selected patterns match. Such a release is never silently skipped and stays ineligible as the `latest` firmware target.

### nRF52 Bootloader Releases

When `CHECK_BOOTLOADERS` is enabled (or `fetchtastic download --bootloaders` is passed for one run), Fetchtastic consumes the Meshtastic maintenance manifest at `https://api.meshtastic.org/resource/maintenanceUf2`, which describes the current release of the Meshtastic-maintained [nRF52_Bootloader](https://github.com/meshtastic/nRF52_Bootloader) fork. For each of your selected firmware targets that the manifest lists as supported, Fetchtastic downloads two verified assets into `bootloaders/<tag>/` beside `firmware/`:

- `update-<slug>_bootloader-<tag>_nosd.uf2` — the drag-and-drop UF2 bootloader update image
- `<slug>_bootloader-<tag>_s140_<softDevice>.zip` — the BLE DFU package

Behavior and limits:

- **Target mapping.** Targets are derived from both `SELECTED_FIRMWARE_ASSETS` and `EXTRACT_PATTERNS`, resolved into one deduplicated pattern list. Missing or null keys contribute no patterns; malformed non-null values fail the bootloader check before manifest retrieval rather than reporting an up-to-date run. `SELECTED_FIRMWARE_ASSETS` names downloaded release assets (including family archives); `EXTRACT_PATTERNS` names board files inside those archives. A board-level pattern maps to a manifest target by exact name or by a `-`/`_`-bounded prefix/suffix of one (so `t1000-e-` maps to the `tracker-t1000-e` target). Wildcard patterns work but are skipped as ambiguous when they match more than one target. Patterns that match no supported target (for example `device-` or `rak4631_eth`) are reported and skipped, never guessed.
- **Digest verification.** Every downloaded asset is SHA-256 verified against the digest the manifest supplies for exactly that asset: the UF2 digest comes from the `otafixByBoardId` entries that resolve to the target's board slug, the BLE DFU zip digest from the target's `otafixBleDfuByTarget` entry. A target whose UF2 digest is missing or ambiguous across manifest entries is skipped with a clear report rather than downloaded unverified.
- **Retention.** After every planned asset is reverified and the new tag is tracked, recorded releases outside the `BOOTLOADER_VERSIONS_TO_KEEP` window (default `1`, minimum `1`) are removed. The tracked current release is always kept, and within the window the newest managed releases are retained by semantic-version order; managed tags that do not parse as versions rank below every versioned tag and are removed first when the window is exhausted. Unrecorded directories, modified files, and unrelated files are left alone. The `latest` relative symlink is best effort and respects `CREATE_LATEST_SYMLINKS`. A cache refresh preserves the previous verified tracking tag. `fetchtastic clean` ignores the retention window and removes every verified managed bootloader release.
- **Default off, no flashing.** With `CHECK_BOOTLOADERS` unset or false, nothing is fetched, written, or notified. Fetchtastic downloads bootloaders for you to install manually; it never flashes them, rewrites hex files, or touches firmware app images. Only install the assets whose slug matches your exact board.
- **Limitations.** The manifest is the single source of truth; if upstream has not yet published a bootloader for one of your targets (or provides no BLE DFU package for it), Fetchtastic reports the target as skipped. Manifest-level digest coverage is verified per asset as described above; assets without a trustworthy manifest digest are never downloaded.
- **Notifications.** `NOTIFY_ON_BOOTLOADERS` (default `false`) controls whether downloaded bootloader release tags are included in NTFY notifications. When disabled, downloads are still logged locally and counted in download summaries.

Firmware `latest` points only to a complete release with at least one selected non-manifest firmware payload asset. Manifest-only releases and revoked-release skips do not qualify.

### Firmware Nightly Builds

When `CHECK_FIRMWARE_NIGHTLIES` is enabled, Fetchtastic checks a rolling experimental firmware source at `https://nightly.meshtastic.org` (a Cloudflare R2 bucket; previously `meshtastic.github.io/firmware-nightly`, which stopped refreshing after `meshtastic/firmware#11719`).

The layout is flat at the bucket root: `index.json`, the release-level `firmware-<version>.<hash>.json` manifest, per-device `firmware-<board>-<version>.<hash>.mt.json` manifests, and the binary artifacts themselves.

Each publish replaces the rolling upstream contents. Existing configurations remain disabled unless you opt in.

Nightly builds are stored separately from stable and prerelease firmware under `firmware/nightlies/<build_id>/`, where `<build_id>` is the immutable build identity parsed from the single release-level manifest (`firmware-<version>.<hash>.json`, for example `firmware-2.8.0.f52e2ea.json` → `2.8.0.f52e2ea`). Two distinct artifacts track the newest nightly, and they must not be confused:

- **Cache tracking file** `latest_firmware_nightly.json` lives in the fetchtastic cache directory and records the build-id that has been fully downloaded and tracked. It is written only after every selected asset downloads and validates successfully.
- **Filesystem `latest` pointer** is an optional relative symlink `firmware/nightlies/latest` pointing at the retained build directory. It is created only when `CREATE_LATEST_SYMLINKS` is enabled, and only after the same successful transaction that writes the cache tracking file.

`FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP` (default `1`, minimum `1` when nightlies are enabled) controls how many nightly build directories are retained when cleanup runs. Because each nightly publish replaces the rolling upstream contents, older build directories are pruned as new builds arrive.

`NOTIFY_ON_FIRMWARE_NIGHTLIES` (default `false`) controls whether nightly downloads trigger NTFY notifications. When disabled, nightly downloads are still logged locally and counted in download summaries, but no push notification is sent.

Nightly asset selection uses `EXTRACT_PATTERNS` (falling back to `SELECTED_PRERELEASE_ASSETS` when `EXTRACT_PATTERNS` is absent), the same extraction-pattern matcher used by repository prereleases — the firmware-nightly directory is a flat direct-file listing, not a stable archive. `SELECTED_FIRMWARE_ASSETS` (the stable archive selection key) is not used for nightly direct files.

The release-level manifest (`firmware-<build_id>.json`) is always included exactly once; matching per-device manifest (`*.mt.json`) and matching published payloads (`.uf2`, `.bin`, `-ota.zip`, etc.) are included when their filename matches an extraction pattern. Per-target manifests can also describe debug `.elf` build outputs, but upstream packages those separately and does not publish them at the nightly bucket root, so Fetchtastic ignores those entries.

`EXCLUDE_PATTERNS` (case-insensitive) are applied to every non-manifest entry — typical excludes are `*.hex` and `*rak4631_*` (underscore device variants). When no extraction patterns are configured, the nightly check fails closed (no files are selected and the run is marked incomplete); configure `EXTRACT_PATTERNS` to select device files. Stable archive (`SELECTED_FIRMWARE_ASSETS`) selection is separate and applies only to GitHub Release firmware assets.

Flasher helper scripts (`device-install.sh`, `device-update.sh`, and their Windows `device-install.bat` / `device-update.bat` counterparts) are not part of the nightly R2 bucket but are fetched alongside the build from the meshtastic/firmware repo at the same git commit the build was produced from, so their version always matches the firmware.

They land in the same `firmware/nightlies/<build_id>/` directory; only the shell-script variants are chmodded executable on non-Windows hosts, and the `.bat` files are never given executable bits.

To include them, add `device-` to `EXTRACT_PATTERNS`. When `index.json` is missing a usable `commit` SHA, the helpers are omitted rather than fetched from an unrelated version.

## Firmware Extraction

| Key                 | Default                     | Description                                                                                               |
| ------------------- | --------------------------- | --------------------------------------------------------------------------------------------------------- |
| `AUTO_EXTRACT`      | setup choice                | Extracts selected files from downloaded firmware zip archives.                                            |
| `EXTRACT_PATTERNS`  | setup choice                | Include patterns for extracted firmware files.                                                            |
| `EXCLUDE_PATTERNS`  | recommended list from setup | Exclude patterns for extraction and selected download paths.                                              |
| `SELECTED_PATTERNS` | unset                       | Generic compatibility selection key used by shared downloader helpers when a more specific key is absent. |

Extraction failures are treated as release failures for latest-pointer eligibility when extraction is enabled.

## Prereleases

There are two prerelease paths:

- Client app prereleases from GitHub releases, stored under `app/prerelease/<version>/`.
- Firmware repo-prereleases discovered from `meshtastic.github.io`, stored under `firmware/prerelease/<dir>/`.

| Key                                    | Default             | Description                                                           |
| -------------------------------------- | ------------------- | --------------------------------------------------------------------- |
| `CHECK_PRERELEASES`                    | setup choice        | Legacy firmware prerelease switch.                                    |
| `CHECK_FIRMWARE_PRERELEASES`           | `CHECK_PRERELEASES` | Enables firmware repo-prerelease discovery and downloads.             |
| `SELECTED_PRERELEASE_ASSETS`           | setup choice        | Firmware prerelease asset patterns.                                   |
| `FIRMWARE_PRERELEASE_INCLUDE_PATTERNS` | unset               | Optional include filter for firmware repo-prerelease directory names. |
| `FIRMWARE_PRERELEASE_EXCLUDE_PATTERNS` | unset               | Optional exclude filter for firmware repo-prerelease directory names. |

Repo-prerelease latest is chronology-first. Fetchtastic prefers prerelease history `added_at` / commit chronology for real active history entries, and falls back to deterministic prerelease directory ordering only when chronology is unavailable.

Client app channel tags (`-internal.N`, `-closed.N`, `-open.N`) compare by release base first and then by stage (`internal < closed < open < stable`) and numeric suffix; channel tags are prereleases. Only newly tracked client app prerelease tags are reported as downloaded in notifications; older active tags backfilled for missing selected assets are downloaded and tracked without being reported as previously downloaded versions. The latest client app release tracking records the semantic maximum completed stable release, and the legacy client app prerelease tracking file is reconciled with active prereleases or removed when none remain.

### Prerelease Admission

Firmware repo-prerelease selection admits any active prerelease base whose parsed release is strictly newer than the latest stable release. This includes higher minor versions: for example, when the latest stable firmware is `2.7.26`, an active `2.8.x` prerelease base is admitted. Bases equal to or older than stable, and bases that cannot be parsed, are rejected. The latest stable release is the admission floor; there is no separate higher-minor cutoff.

## Download Reliability

| Key                           | Default | Description                                                           |
| ----------------------------- | ------- | --------------------------------------------------------------------- |
| `MAX_RETRIES`                 | `3`     | Number of orchestrator retry attempts for retryable failed downloads. |
| `RETRY_DELAY_SECONDS`         | `0`     | Base delay before retrying failed downloads.                          |
| `RETRY_BACKOFF_FACTOR`        | `2.0`   | Exponential backoff multiplier for orchestrator retries.              |
| `MAX_PARALLEL_RELEASE_CHECKS` | `4`     | Worker count for parallel release completeness checks.                |
| `MAX_CONCURRENT_DOWNLOADS`    | `5`     | Async download concurrency limit.                                     |
| `MAX_DOWNLOAD_RETRIES`        | `5`     | Async download retry count.                                           |
| `DOWNLOAD_RETRY_DELAY`        | `1.0`   | Async download retry delay.                                           |
| `NTFY_REQUEST_TIMEOUT`        | `10`    | Notification request timeout override.                                |

Invalid numeric values fall back to safe defaults or are clamped to valid ranges.

## Notifications And Automation

| Key                       | Description                                                        |
| ------------------------- | ------------------------------------------------------------------ |
| `NTFY_TOPIC`              | Topic used for push notifications.                                 |
| `NTFY_SERVER`             | NTFY server URL when customized.                                   |
| `NOTIFY_ON_DOWNLOAD_ONLY` | When true, sends notifications only when new files are downloaded. |

Platform integration options such as Windows shortcuts, startup entries, Termux boot scripts, and cron jobs are usually safer to manage through `fetchtastic setup` because they affect files outside the YAML configuration.

## Compatibility And Metadata Keys

Fetchtastic may write metadata such as `LAST_SETUP_DATE` and `LAST_SETUP_VERSION` after setup. Older configs can also contain `BASE_DIR` or `VERSIONS_TO_KEEP`; these are retained for compatibility but new configs should prefer `DOWNLOAD_DIR`, `APP_VERSIONS_TO_KEEP`, and `FIRMWARE_VERSIONS_TO_KEEP`.

## Example

```yaml
DOWNLOAD_DIR: ~/Downloads/Meshtastic
SAVE_CLIENT_APPS: true
SELECTED_APP_ASSETS:
  - app-fdroid-universal-release.apk
  - Meshtastic*.dmg
APP_VERSIONS_TO_KEEP: 2
CHECK_APP_PRERELEASES: true

SAVE_FIRMWARE: true
SELECTED_FIRMWARE_ASSETS:
  - rak4631
  - tbeam
FIRMWARE_VERSIONS_TO_KEEP: 2
KEEP_LAST_BETA: false
FILTER_REVOKED_RELEASES: true
CREATE_LATEST_SYMLINKS: true

# Firmware nightly builds (opt-in, disabled by default)
CHECK_FIRMWARE_NIGHTLIES: false
FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP: 1
NOTIFY_ON_FIRMWARE_NIGHTLIES: false

# nRF52 bootloader releases (opt-in, disabled by default)
CHECK_BOOTLOADERS: false
BOOTLOADER_VERSIONS_TO_KEEP: 1
NOTIFY_ON_BOOTLOADERS: false

AUTO_EXTRACT: true
EXTRACT_PATTERNS:
  - rak4631-
EXCLUDE_PATTERNS:
  - "*debug-symbols*"

MAX_RETRIES: 3
MAX_PARALLEL_RELEASE_CHECKS: 4
```
