"""
Constants and configuration values for Fetchtastic.

This module contains all hardcoded values, URLs, timeouts, and other constants
used throughout the application.
"""

from enum import Enum

# GitHub API URLs
GITHUB_API_BASE = "https://api.github.com/repos"
MESHTASTIC_CLIENT_APP_RELEASES_URL = (
    f"{GITHUB_API_BASE}/meshtastic/Meshtastic-Android/releases"
)
MESHTASTIC_CLIENT_APP_SNAPSHOT_TAG = "snapshot"
MESHTASTIC_CLIENT_APP_SNAPSHOT_RELEASE_URL = (
    f"{MESHTASTIC_CLIENT_APP_RELEASES_URL}/tags/{MESHTASTIC_CLIENT_APP_SNAPSHOT_TAG}"
)
MESHTASTIC_FIRMWARE_RELEASES_URL = f"{GITHUB_API_BASE}/meshtastic/firmware/releases"
# Legacy imports refer to the shared client app source.
MESHTASTIC_ANDROID_RELEASES_URL = MESHTASTIC_CLIENT_APP_RELEASES_URL
MESHTASTIC_DESKTOP_RELEASES_URL = MESHTASTIC_CLIENT_APP_RELEASES_URL
MESHTASTIC_ANDROID_SNAPSHOT_TAG = MESHTASTIC_CLIENT_APP_SNAPSHOT_TAG
MESHTASTIC_ANDROID_SNAPSHOT_RELEASE_URL = MESHTASTIC_CLIENT_APP_SNAPSHOT_RELEASE_URL
MESHTASTIC_GITHUB_IO_CONTENTS_URL = (
    f"{GITHUB_API_BASE}/meshtastic/meshtastic.github.io/contents"
)
MESHTASTIC_REPO_URL = "https://meshtastic.github.io"

# Network timeouts and delays (in seconds)
GITHUB_API_TIMEOUT = 10
NTFY_REQUEST_TIMEOUT = 10
PRERELEASE_REQUEST_TIMEOUT = 30
CRON_COMMAND_TIMEOUT_SECONDS = 30

API_CALL_DELAY = 0.1  # Small delay to be respectful to GitHub API
GITHUB_MAX_PER_PAGE = 100
# Download and retry settings
RELEASE_SCAN_COUNT = 10


# Windows-specific retry settings
WINDOWS_MAX_REPLACE_RETRIES = 3
WINDOWS_INITIAL_RETRY_DELAY = 1.0  # seconds

# File and directory names
REPO_DOWNLOADS_DIR = "repo-dls"
FIRMWARE_PRERELEASES_DIR_NAME = "prerelease"
APP_PRERELEASES_DIR_NAME = "prerelease"
APK_PRERELEASES_DIR_NAME = APP_PRERELEASES_DIR_NAME
DESKTOP_PRERELEASES_DIR_NAME = APP_PRERELEASES_DIR_NAME
APP_SNAPSHOTS_DIR_NAME = "snapshots"
FIRMWARE_DIR_PREFIX = "firmware-"
FIRMWARE_DIR_NAME = "firmware"
# Opt-in rolling firmware-nightly source. As of meshtastic/firmware#11719
# (merged 2026-09-08) the nightly host is nightly.meshtastic.org (a
# Cloudflare R2 bucket). The legacy meshtastic.github.io/firmware-nightly
# folder is no longer refreshed. Separate from the CI workflow named
# "nightly", from stable firmware releases, and from prerelease firmware
# directories.
FIRMWARE_NIGHTLY_SOURCE_DIR = "firmware-nightly"
FIRMWARE_NIGHTLIES_DIR_NAME = "nightlies"
# Public nightly host (Cloudflare R2 bucket behind nightly.meshtastic.org).
# Stable/alpha/prerelease/event firmware are unchanged and still come from
# meshtastic.github.io. The layout is flat at the bucket root:
#   /index.json
#   /firmware-<version>.<hash>.json            # release-level manifest
#   /firmware-<board>-<version>.<hash>.mt.json # per-target manifest
#   /firmware-<board>-<version>.<hash>.bin
#   /firmware-<board>-<version>.<hash>.factory.bin
#   /release_notes.md                          # manually maintained
# Per-target manifests may mention debug ``.elf`` build outputs, but upstream
# packages those separately and does not publish them at the nightly root.
# No directory listing is served at the bucket root; callers must drive
# off index.json + the manifest files, never enumerate the bucket.
FIRMWARE_NIGHTLY_BASE_URL = "https://nightly.meshtastic.org"
FIRMWARE_NIGHTLY_INDEX_FILENAME = "index.json"
# Short TTL for mutable nightly pointer/release metadata. Target manifests use
# a separate longer bounded TTL because their URLs include the nightly build id.
FIRMWARE_NIGHTLY_MANIFEST_CACHE_EXPIRY_SECONDS = 5 * 60  # 5 minutes
# Target manifests are version-addressed by the nightly build id and fan out to
# ~150 board-specific requests. Keep them for one daily nightly cycle so routine
# reruns do not refetch the entire manifest graph; explicit cache clears / force
# refreshes still bypass this cache when needed.
FIRMWARE_NIGHTLY_TARGET_MANIFEST_CACHE_EXPIRY_SECONDS = 24 * 60 * 60  # 24 hours
# Helper scripts (device-install.sh/.bat, device-update.sh/.bat) are not part
# of the nightly R2 bucket. They're published in the meshtastic/firmware
# repo's bin/ directory and fetched directly from raw.githubusercontent.com,
# pinned to the same git commit as the nightly build (carried in index.json's
# ``commit`` field) so the helper version always matches the firmware. The
# Windows .bat variants ship alongside the shell scripts so hosts without a
# POSIX shell get native flashers. Synthetic entries are appended to the
# nightly listing so the existing selector / downloader / validator pipeline
# treats them like any other nightly asset; the selector's pattern gate keeps
# them out of the selection when EXTRACT_PATTERNS doesn't include ``device-``.
# Only the shell variants are chmodded executable; .bat files never are.

# nRF52 bootloader source: the Meshtastic-maintained nRF52_Bootloader fork.
# A single manifest at api.meshtastic.org describes the current bootloader
# release (tag, asset base URL, per-target BLE DFU entries, per-board-ID UF2
# digests). Fetchtastic consumes it only when explicitly opted in via
# CHECK_BOOTLOADERS (default False) or `fetchtastic download --bootloaders`.
MESHTASTIC_BOOTLOADER_MANIFEST_URL = (
    "https://api.meshtastic.org/resource/maintenanceUf2"
)
# The manifest changes only when upstream publishes a new bootloader release.
# A 10-minute TTL matches the releases API cache so routine reruns re-read one
# small JSON document at most, and --force-download bypasses it.
BOOTLOADER_MANIFEST_CACHE_EXPIRY_SECONDS = 10 * 60
# Release assets are tens-to-hundreds of KB; a generous cap aborts runaway or
# hijacked downloads instead of writing unbounded data to disk.
MAX_BOOTLOADER_ASSET_BYTES = 32 * 1024 * 1024
# Download retries for bootloader manifest and asset fetches.
BOOTLOADER_HTTP_MAX_RETRIES = 2
BOOTLOADER_HTTP_RETRY_STATUSES = (429, 500, 502, 503, 504)
BOOTLOADERS_DIR_NAME = "bootloaders"
FIRMWARE_NIGHTLY_HELPER_BASE_URL = (
    "https://raw.githubusercontent.com/meshtastic/firmware"
)
FIRMWARE_NIGHTLY_HELPER_SCRIPTS = (
    "device-install.sh",
    "device-update.sh",
    "device-install.bat",
    "device-update.bat",
)
APKS_DIR_NAME = "apks"
APP_DIR_NAME = "app"
LATEST_POINTER_NAME = "latest"
# Compatibility-only aliases: legacy Android/Desktop references map to unified
# app storage. They are NOT used to drive new storage logic. The primary
# client-app storage layout is app/<version>/, app/prerelease/<version>/, and
# app/snapshots/<versionCode>/ with no platform subdirectories.
ANDROID_DIR_NAME = APP_DIR_NAME
DESKTOP_DIR_NAME = APP_DIR_NAME
LATEST_ANDROID_RELEASE_JSON_FILE = "latest_android_release.json"
LATEST_ANDROID_PRERELEASE_JSON_FILE = "latest_android_prerelease.json"
LATEST_FIRMWARE_PRERELEASE_JSON_FILE = "latest_firmware_prerelease.json"
LATEST_FIRMWARE_NIGHTLY_JSON_FILE = "latest_firmware_nightly.json"
FIRMWARE_NIGHTLY_MISSING_MANIFESTS_JSON_FILE = "firmware_nightly_missing_manifests.json"
LATEST_FIRMWARE_RELEASE_JSON_FILE = "latest_firmware_release.json"
BOOTLOADER_TRACKING_JSON_FILE = "bootloader_tracking.json"
LATEST_DESKTOP_RELEASE_JSON_FILE = "latest_desktop_release.json"
LATEST_DESKTOP_PRERELEASE_JSON_FILE = "latest_desktop_prerelease.json"
LATEST_CLIENT_APP_RELEASE_JSON_FILE = "latest_client_app_release.json"
LATEST_CLIENT_APP_PRERELEASE_JSON_FILE = "latest_client_app_prerelease.json"
LATEST_APP_SNAPSHOT_JSON_FILE = "latest_app_snapshot.json"
DESKTOP_RELEASE_HISTORY_JSON_FILE = "desktop_release_history.json"
ANDROID_RELEASE_HISTORY_JSON_FILE = "android_release_history.json"
CLIENT_APP_RELEASE_HISTORY_JSON_FILE = "client_app_release_history.json"
FIRMWARE_RELEASE_HISTORY_JSON_FILE = "firmware_release_history.json"
PRERELEASE_TRACKING_JSON_FILE = "prerelease_tracking.json"
PRERELEASE_COMMITS_CACHE_FILE = "prerelease_commits_cache.json"
PRERELEASE_COMMIT_HISTORY_FILE = "prerelease_commit_history.json"
WINDOWS_SHORTCUT_FILE = "fetchtastic_yaml.lnk"

# Regex patterns for parsing prerelease commit messages
PRERELEASE_ADD_COMMIT_PATTERN = (
    r"^(\d+\.\d+\.\d+)\.([a-f0-9]{6,})\s+meshtastic/firmware@(?:[a-f0-9]{6,})"
)
PRERELEASE_DELETE_COMMIT_PATTERN = (
    r"^Delete firmware-(\d+\.\d+\.\d+)\.([a-f0-9]{6,})\s+directory"
)

# Default values for prerelease entries
DEFAULT_PRERELEASE_ACTIVE = False
DEFAULT_PRERELEASE_STATUS = "unknown"
DEFAULT_PRERELEASE_COMMITS_TO_FETCH = 40
DEFAULT_FIRMWARE_VERSIONS_TO_KEEP = 2
DEFAULT_ANDROID_VERSIONS_TO_KEEP = 2
DEFAULT_APP_VERSIONS_TO_KEEP = 2
DEFAULT_KEEP_LAST_BETA = False
DEFAULT_CHECK_APK_PRERELEASES = True
DEFAULT_CHECK_DESKTOP_PRERELEASES = True
DEFAULT_CHECK_APP_PRERELEASES = True
DEFAULT_CHECK_APP_SNAPSHOTS = False
DEFAULT_NOTIFY_ON_SNAPSHOTS = False
DEFAULT_APP_SNAPSHOT_VERSIONS_TO_KEEP = 1
# Opt-in firmware-nightly defaults: disabled, non-notifying, keep latest build only.
DEFAULT_CHECK_FIRMWARE_NIGHTLIES = False
DEFAULT_NOTIFY_ON_FIRMWARE_NIGHTLIES = False
DEFAULT_FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP = 1
# Opt-in nRF52 bootloader defaults: disabled, non-notifying, keep latest tag only
# unless BOOTLOADER_VERSIONS_TO_KEEP widens the retention window.
DEFAULT_CHECK_BOOTLOADERS = False
DEFAULT_NOTIFY_ON_BOOTLOADERS = False
DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP = 1
DEFAULT_DESKTOP_VERSIONS_TO_KEEP = 2
DEFAULT_ADD_CHANNEL_SUFFIXES_TO_DIRECTORIES = True
DEFAULT_PRESERVE_LEGACY_FIRMWARE_BASE_DIRS = True
DEFAULT_FILTER_REVOKED_RELEASES = True
DEFAULT_CREATE_LATEST_SYMLINKS = True
STORAGE_CHANNEL_SUFFIXES = frozenset({"alpha", "beta", "rc"})
MAX_RETRY_DELAY = 60  # Cap exponential backoff at 60 seconds
EXECUTABLE_PERMISSIONS = 0o755

# Snapshot debug-build versionCode pattern (shared to avoid divergence)
SNAPSHOT_VERSION_CODE_PATTERN = r"-debug-(\d+)\.apk$"

# Firmware-nightly release-manifest build-id pattern.
# Matches only the single release-level manifest (firmware-<version>.<hash>.json)
# and rejects per-device manifests (firmware-<device>-<version>.<hash>.mt.json),
# firmware zips, and unrelated files.  The captured build-id (e.g. 2.8.0.f52e2ea)
# is the immutable identity for the whole nightly build.  Apply with re.IGNORECASE.
FIRMWARE_NIGHTLY_MANIFEST_PATTERN = r"^firmware-(\d+\.\d+\.\d+\.[a-f0-9]{6,})\.json$"

# Download configuration defaults
DEFAULT_CONNECT_RETRIES = 5
DEFAULT_BACKOFF_FACTOR = 0.3
DEFAULT_REQUEST_TIMEOUT = 30
DEFAULT_CHUNK_SIZE = 8192

# HTTP status code thresholds
HTTP_STATUS_ERROR_THRESHOLD = 400  # Client/server error boundary
HTTP_STATUS_RETRY_THRESHOLD = 500  # Server errors are retryable

# File size constants
BYTES_PER_MEGABYTE = 1024 * 1024  # 1 MB = 1,048,576 bytes
FILE_SIZE_MB_LOGGING_THRESHOLD = 1.0  # Log in MB if >= this value

# Rate limit defaults
RATE_LIMIT_REMAINING_DEFAULT = 60  # GitHub default for unauthenticated


# Directories that Fetchtastic manages and can safely clean
MANAGED_DIRECTORIES = (
    REPO_DOWNLOADS_DIR,
    FIRMWARE_DIR_NAME,
    APKS_DIR_NAME,
    APP_DIR_NAME,
)

# Default configuration values


# File extensions and patterns
APK_EXTENSION = ".apk"
DESKTOP_EXTENSIONS = (".dmg", ".msi", ".exe", ".deb", ".rpm", ".appimage")
ZIP_EXTENSION = ".zip"
SHELL_SCRIPT_EXTENSION = ".sh"
FIRMWARE_MANIFEST_EXTENSION = ".mt.json"

# Clean operation messages
MSG_REMOVED_MANAGED_DIR = "Removed managed directory: {path}"
MSG_REMOVED_MANAGED_FILE = "Removed managed file: {path}"
MSG_FAILED_DELETE_MANAGED_FILE = "Failed to delete managed file {path}. Reason: {error}"
MSG_FAILED_DELETE_MANAGED_DIR = (
    "Failed to delete managed directory {path}. Reason: {error}"
)
MSG_CLEANED_MANAGED_DIRS = "Cleaned managed directories from: {path}"
MSG_PRESERVE_OTHER_FILES = "Note: Only Fetchtastic-managed directories were removed. Other files were preserved."

# Logging configuration
LOGGER_NAME = "fetchtastic"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
INFO_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"
DEBUG_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(name)s: %(message)s"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
LOG_FILE_BACKUP_COUNT = 5

# Version validation regex - supports semantic versions with optional prerelease and build metadata
VERSION_REGEX_PATTERN = (
    r"^\d+\.\d+\.\d+"  # core version (major.minor.patch)
    r"(?:\.[a-f0-9]+)?"  # optional hex hash (e.g., .f93d031)
    r"(?:[-\.]?(?:rc|dev|b|beta|alpha)\d+)?"  # optional prerelease (rc1, dev1, b1, beta1, alpha1)
    r"(?:\+[0-9A-Za-z]+)?"  # optional local/build metadata (e.g., +local)
    r"$"
)

# Default extraction patterns (examples for documentation)
DEFAULT_EXTRACTION_PATTERNS = [
    # Device families: each token matches firmware images for that board.
    "rak4631-",  # RAK4631 base family (hyphen form)
    "tbeam",  # T-Beam family
    "t1000-e-",  # T1000-E family
    "tlora-v2-1-1_6-",  # TLORA V2.1.1_6 variant line
    # Non-device artifacts bundled with firmware releases.
    "device-",  # device-install.sh / device-update.sh setup scripts
    "littlefs-",  # LittleFS filesystem images
    "bleota",  # BLE OTA blobs (bleota.bin, bleota-c3.bin, bleota-s3.bin)
    # ESP32 OTA helper binaries (covers esp32, esp32s3, esp32c3, esp32c6).
    "mt-",
    # nRF52 factory erase / recovery UF2 files (not normal update images).
    "factory_erase",
]

# Configuration file names
CONFIG_FILE_NAME = "fetchtastic.yaml"
MESHTASTIC_DIR_NAME = "Meshtastic"

# Files that Fetchtastic manages and can safely clean
# Note: CONFIG_FILE_NAME is included for safety, though it's typically in CONFIG_DIR
MANAGED_FILES = (
    CONFIG_FILE_NAME,
    WINDOWS_SHORTCUT_FILE,
)

# Environment variable names
LOG_LEVEL_ENV_VAR = "FETCHTASTIC_LOG_LEVEL"

# Device Hardware API Configuration
DEVICE_HARDWARE_API_URL = "https://api.meshtastic.org/resource/deviceHardware"
DEVICE_HARDWARE_CACHE_HOURS = 24

# Cache configuration
COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS = 24

# Cache schema versions - bump when cache format changes

# GitHub Releases API cache schema version
#
# Used by:
# - FirmwareDownloader (meshtastic/firmware/releases)
# - MeshtasticAndroidAppDownloader (meshtastic/Meshtastic-Android/releases)
#
# Both downloaders share the same cache file (releases.json) and data format
# because they query the same GitHub API endpoint structure. Schema validates:
# - tag_name: string, required
# - prerelease: boolean, required
# - published_at: ISO-8601 string or null, optional
#
# Schema versioning:
# - Entries with mismatched schema_version are rejected (cache miss).
# - No migration is performed; fresh data is automatically fetched from GitHub API.
# - Given the short cache expiry, users will transparently upgrade.
# - When bumping version: update this constant and mention in release notes.
GITHUB_RELEASES_CACHE_SCHEMA_VERSION = "1.0"

# Releases API responses are cached for 10 minutes to balance API rate limiting
# with reasonably fresh data. Users can use --force-download to bypass cache.
RELEASES_CACHE_EXPIRY_HOURS = 10 / 60  # 10 minutes (in hours)
# Prerelease contents rarely change once a commit is published, so cache for a longer duration.
FIRMWARE_PRERELEASE_DIR_CACHE_EXPIRY_SECONDS = 24 * 60 * 60  # 24 hours
# Keep prerelease commit history fresh for a typical download run (5 minutes)
PRERELEASE_COMMITS_CACHE_EXPIRY_SECONDS = 5 * 60  # 5 minutes

# File Type Patterns (non-device-specific patterns)
FILE_TYPE_PREFIXES = {
    "device-",  # device-install.sh, device-update.sh
    "bleota",  # bleota.bin, bleota-c3.bin, bleota-s3.bin
}

# Standard file type identifiers used across download results
FILE_TYPE_ANDROID = "android"
FILE_TYPE_ANDROID_PRERELEASE = "android_prerelease"
FILE_TYPE_CLIENT_APP = "client_app"
FILE_TYPE_CLIENT_APP_PRERELEASE = "client_app_prerelease"
FILE_TYPE_APP_SNAPSHOT = "app_snapshot"
FILE_TYPE_FIRMWARE = "firmware"
FILE_TYPE_FIRMWARE_PRERELEASE = "firmware_prerelease"
FILE_TYPE_FIRMWARE_PRERELEASE_REPO = "firmware_prerelease_repo"
FILE_TYPE_FIRMWARE_MANIFEST = "firmware_manifest"
# Rolling firmware-nightly build (identity is the build-id, not a release tag).
# Deliberately NOT a member of FIRMWARE_FILE_TYPES: that set drives the stable/
# prerelease notification-summary path in cli_integration (the is_firmware
# branch treats every member as a versioned firmware release).  Nightly builds
# are a separate rolling identity and notify off by default, so they follow the
# FILE_TYPE_APP_SNAPSHOT precedent: a standalone type handled by a dedicated
# path rather than the generic firmware-summary bucket.
FILE_TYPE_FIRMWARE_NIGHTLY = "firmware_nightly"
# nRF52 bootloader assets. Deliberately NOT a member of FIRMWARE_FILE_TYPES:
# bootloaders are an opt-in, non-firmware source reported like app snapshots
# (dedicated summary path, notifications off by default), and bootloader files
# must never be counted or flashed as firmware app images.
FILE_TYPE_BOOTLOADER = "bootloader"
FILE_TYPE_DESKTOP = "desktop"
FILE_TYPE_DESKTOP_PRERELEASE = "desktop_prerelease"
FILE_TYPE_REPOSITORY = "repository"
FILE_TYPE_UNKNOWN = "unknown"

# Standard error type identifiers used across download results
ERROR_TYPE_NETWORK = "network_error"
ERROR_TYPE_VALIDATION = "validation_error"
ERROR_TYPE_FILESYSTEM = "filesystem_error"
ERROR_TYPE_EXTRACTION = "extraction_error"
ERROR_TYPE_RETRY_FAILURE = "retry_failure"
ERROR_TYPE_UNKNOWN = "unknown_error"
ERROR_TYPE_REVOKED_RELEASE = "revoked_release"

# File type sets for efficient categorization (defined once for performance)
FIRMWARE_FILE_TYPES = {
    FILE_TYPE_FIRMWARE,
    FILE_TYPE_FIRMWARE_PRERELEASE,
    FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
    FILE_TYPE_FIRMWARE_MANIFEST,
}
ANDROID_FILE_TYPES = {
    FILE_TYPE_ANDROID,
    FILE_TYPE_ANDROID_PRERELEASE,
}
CLIENT_APP_FILE_TYPES = {
    FILE_TYPE_CLIENT_APP,
    FILE_TYPE_CLIENT_APP_PRERELEASE,
}
DESKTOP_FILE_TYPES = {
    FILE_TYPE_DESKTOP,
    FILE_TYPE_DESKTOP_PRERELEASE,
}

ANDROID_ARCHITECTURES = {
    "arm64": "arm64-v8a",
    "armv7": "armeabi-v7a",
    "x86_64": "x86_64",
    "universal": "universal",
}

DEFAULT_ARCH_PREFERENCE = "universal"


class NightlyRunState(Enum):
    """Run-scoped state of the firmware-nightly transaction.

    Reported outcomes are derived from this state rather than from individual
    nightly asset download results, so that only a fully finalized transaction
    (every asset valid AND tracking persisted) with at least one genuinely
    downloaded asset (``was_skipped=False``) is surfaced as a download.

    State hierarchy:

    - ``UNCHECKED`` — nightlies not processed (disabled, or pipeline not reached).
    - ``CHECK_FAILED`` — source fetch error, malformed listing, or ambiguous
      generation (zero/multiple unique build-ids). Not a download; not
      "up to date"; distinct from an empty-but-valid listing.
    - ``MAINTENANCE_ONLY`` — build already tracked and complete; retention,
      pointer, and executable-metadata repair ran without rewriting tracking
      or reporting a download. Also set when a transaction finalizes but every
      selected asset was ``was_skipped=True`` (reconciliation, not download).
    - ``ALREADY_COMPLETE`` — legacy alias retained for tests that predate
      ``MAINTENANCE_ONLY``; set when ``should_process_nightly`` returns False
      before maintenance runs.
    - ``ATTEMPTED_INCOMPLETE`` — assets were downloaded but at least one
      failed; tracking, pointer, and cleanup deferred. Tracking failure
      during finalization also lands here.
    - ``FINALIZED_WITH_DOWNLOAD`` — every selected asset valid, tracking
      persisted, and at least one asset was genuinely downloaded
      (``was_skipped=False``). This is the only state that surfaces as a
      download in reporting/notifications.
    - ``FINALIZED`` — retained for backward compatibility with existing
      tests; production code sets ``FINALIZED_WITH_DOWNLOAD`` instead.
    """

    UNCHECKED = "unchecked"
    CHECK_FAILED = "check_failed"
    ALREADY_COMPLETE = "already_complete"
    MAINTENANCE_ONLY = "maintenance_only"
    ATTEMPTED_INCOMPLETE = "attempted_incomplete"
    FINALIZED_WITH_DOWNLOAD = "finalized_with_download"
    FINALIZED = "finalized"
