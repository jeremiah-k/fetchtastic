"""
Regression-contract suite for opt-in rolling firmware-nightly downloads.

Firmware nightlies are a rolling flat directory published at
``meshtastic.github.io/firmware-nightly`` containing ~487 files and one
release-level manifest (``firmware-<version>.<hash>.json``) that identifies
an immutable build (e.g. ``2.8.0.f52e2ea``).

This feature is **separate** from:
  - the workflow named "nightly" (a CI schedule, not a firmware source);
  - stable firmware releases (GitHub Releases API);
  - prerelease firmware directories (``firmware-<version>.<hash>`` dirs).

It is opt-in, snapshot-like in lifecycle, and reuses the firmware
GitHub-contents transport and asset-selection patterns.

These tests lock the implemented nightly contract: any failure indicates a
regression (a required constant or method went missing, or documented
behavior changed).  Each symbol is accessed via ``getattr``/``hasattr`` so
the module collects cleanly even when an API is partially absent.
"""

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import requests

from fetchtastic import constants
from fetchtastic.constants import (
    FIRMWARE_DIR_NAME,
    FIRMWARE_NIGHTLY_BASE_URL,
    FIRMWARE_PRERELEASES_DIR_NAME,
    LATEST_POINTER_NAME,
)
from fetchtastic.download.cache import CacheManager
from fetchtastic.download.firmware import FirmwareReleaseDownloader
from fetchtastic.download.interfaces import DownloadResult, Release
from fetchtastic.download.prerelease_history import PrereleaseHistoryManager

NIGHTLY_BASE = FIRMWARE_NIGHTLY_BASE_URL

pytestmark = [pytest.mark.core_downloads, pytest.mark.unit]

# ------------------------------------------------------------------
# Nightly API surface — constants (defined in fetchtastic.constants)
# ------------------------------------------------------------------
# DEFAULT_CHECK_FIRMWARE_NIGHTLIES = False
# FIRMWARE_NIGHTLIES_DIR_NAME = "nightlies"
# LATEST_FIRMWARE_NIGHTLY_JSON_FILE = "latest_firmware_nightly.json"
# FILE_TYPE_FIRMWARE_NIGHTLY = "firmware_nightly"
# FIRMWARE_NIGHTLY_SOURCE_DIR = "firmware-nightly"
# DEFAULT_FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP = 1

# Nightly API surface — methods on FirmwareReleaseDownloader:
#   fetch_firmware_nightlies() -> list[dict]
#   parse_nightly_build_id(name) -> str | None      (static)
#   get_nightly_build_id(entries) -> str | None
#   should_download_nightly(build_id) -> bool
#   should_process_nightly(entries, build_id) -> bool
#   update_nightly_tracking(build_id) -> bool
#   get_selected_nightly_assets(entries, build_id) -> list[dict]
#   is_nightly_complete(build_id) -> bool
#   get_nightly_target_path(build_id, name, *, create=False) -> str
#   download_nightly_asset(entry, build_id) -> DownloadResult
#   cleanup_superseded_nightlies(current_build_id=None) -> int
#   _ensure_nightly_base_dir() -> str
#   _resolve_nightly_dir(build_id) -> str


_NOT_IMPL = "firmware-nightly regression: required API missing"


def _require_method(obj: object, name: str) -> Any:
    """Return ``obj.name`` or fail with a clear missing-API message."""
    method = getattr(obj, name, None)
    assert callable(method), f"{type(obj).__name__}.{name} missing — {_NOT_IMPL}"
    return method


def _require_constant(name: str, expected: Any) -> Any:
    """Return ``constants.name`` or fail if absent / wrong value."""
    value = getattr(constants, name, None)
    assert value is not None, f"constants.{name} missing — {_NOT_IMPL}"
    assert value == expected, f"constants.{name} expected {expected!r}, got {value!r}"
    return value


# ==================================================================
# GitHub Contents entry helpers (model the live API shape accurately)
# ==================================================================

_RAW_BASE = (
    "https://raw.githubusercontent.com/meshtastic/meshtastic.github.io"
    "/main/firmware-nightly"
)


def _contents_entry(name: str, size: int = 1000, entry_type: str = "file") -> dict:
    """Build a GitHub Contents API entry for a file in firmware-nightly/."""
    return {
        "name": name,
        "path": f"firmware-nightly/{name}",
        "download_url": f"{_RAW_BASE}/{name}",
        "size": size,
        "type": entry_type,
    }


# The immutable build identity for the production 2.8 nightly fixture.
BUILD_2_8_0 = "2.8.0.f52e2ea"
MANIFEST_2_8_0 = f"firmware-{BUILD_2_8_0}.json"
# A stale generation build-id used to exercise build-aware selection.
_STALE_BUILD = "2.7.99.abc123"


# ==================================================================
# Nightly-manifest chain helpers (the upstream moved to nightly.meshtastic.org)
# ==================================================================


def _release_manifest_name(build: str = BUILD_2_8_0) -> str:
    """Filename of the synthetic release-level manifest entry."""
    return f"firmware-{build}.json"


def _make_nightly_index_body(
    build: str = BUILD_2_8_0, commit: str = "f52e2ea0000000000000000000000000000000f5"
) -> dict:
    """Mock nightly.meshtastic.org/index.json body."""
    return {
        "version": build,
        "id": f"v{build}",
        "title": f"Meshtastic Firmware {build} Nightly",
        "commit": commit,
    }


def _make_nightly_release_body(
    build: str = BUILD_2_8_0,
    boards: tuple[str, ...] = ("rak4631", "tbeam", "heltec-v3"),
) -> dict:
    """Mock firmware-<build>.json body: {version, targets: [{board, platform}]}."""
    return {
        "version": build,
        "targets": [
            {
                "board": board,
                "platform": "nrf52" if board == "rak4631" else "esp32",
            }
            for board in boards
        ],
    }


def _make_nightly_target_bodies(
    build: str = BUILD_2_8_0,
    boards: tuple[str, ...] = ("rak4631", "tbeam", "heltec-v3"),
) -> dict[str, dict]:
    """Mock firmware-<board>-<build>.mt.json bodies keyed by target id."""
    bodies: dict[str, dict] = {}
    for board in boards:
        if board == "rak4631":
            files = [
                {
                    "name": f"firmware-rak4631-{build}.uf2",
                    "md5": "11111111111111111111111111111111",
                    "bytes": 490_000,
                },
                {
                    "name": f"firmware-rak4631-{build}.hex",
                    "md5": "22222222222222222222222222222222",
                    "bytes": 610_000,
                },
                {
                    "name": f"firmware-rak4631-{build}-ota.zip",
                    "md5": "33333333333333333333333333333333",
                    "bytes": 769_000,
                },
                # The build manifest inventories this debug output, but the
                # nightly publish job packages ELFs separately and does not
                # copy them to the public bucket root.
                {
                    "name": f"firmware-rak4631-{build}.elf",
                    "md5": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "bytes": 2_400_000,
                },
            ]
        elif board == "tbeam":
            files = [
                {
                    "name": f"firmware-tbeam-{build}.bin",
                    "md5": "44444444444444444444444444444444",
                    "bytes": 1_100_000,
                },
                {
                    "name": f"firmware-tbeam-{build}.factory.bin",
                    "md5": "55555555555555555555555555555555",
                    "bytes": 1_050_000,
                },
            ]
        else:  # heltec-v3
            files = [
                {
                    "name": f"firmware-heltec-v3-{build}.bin",
                    "md5": "66666666666666666666666666666666",
                    "bytes": 1_150_000,
                },
            ]
        bodies[f"{board}-{build}"] = {
            "version": build,
            "files": files,
        }
    return bodies


def _make_nightly_listing(build: str = BUILD_2_8_0) -> list[dict]:
    """A compact live-shaped listing of the firmware-nightly directory.

    Models the real flat direct-file publication at
    ``meshtastic.github.io/firmware-nightly``: one release-level manifest,
    per-device direct files (``.uf2``/``.bin``/``.hex``/``-ota.zip``) and
    per-device manifests (``.mt.json``), helper scripts, BLE OTA blobs,
    ESP32 OTA helpers, LittleFS images, ``release_notes.md``, a stale
    generation entry, and an exact duplicate — covering every category the
    build-aware direct-file selector must distinguish. The real directory
    has ~487 files; this subset covers every selection rule.
    """
    return [
        # Release-level manifest — the ONLY file that identifies the build.
        _contents_entry(f"firmware-{build}.json", size=45_000),
        # Exact duplicate of the release manifest (deduped by selector).
        _contents_entry(f"firmware-{build}.json", size=45_000),
        # rak4631 family (hyphen form) — selected by EXTRACT_PATTERNS=['rak4631-'].
        _contents_entry(f"firmware-rak4631-{build}.uf2", size=490_000),
        _contents_entry(f"firmware-rak4631-{build}.hex", size=610_000),
        _contents_entry(f"firmware-rak4631-{build}-ota.zip", size=769_000),
        _contents_entry(f"firmware-rak4631-{build}.elf", size=2_400_000),
        _contents_entry(f"firmware-rak4631-{build}.mt.json", size=3_200),
        # rak4631_eink (underscore variant) — excluded by '*rak4631_*'.
        _contents_entry(f"firmware-rak4631_eink-{build}.uf2", size=495_000),
        _contents_entry(f"firmware-rak4631_eink-{build}.hex", size=615_000),
        _contents_entry(f"firmware-rak4631_eink-{build}-ota.zip", size=771_000),
        _contents_entry(f"firmware-rak4631_eink-{build}.mt.json", size=3_100),
        # Other devices (not selected by 'rak4631-').
        _contents_entry(f"firmware-tbeam-{build}.bin", size=1_100_000),
        _contents_entry(f"firmware-tbeam-{build}.factory.bin", size=1_050_000),
        _contents_entry(f"firmware-tbeam-{build}.mt.json", size=3_100),
        _contents_entry(f"firmware-heltec-v3-{build}.bin", size=1_150_000),
        _contents_entry(f"firmware-heltec-v3-{build}.mt.json", size=3_150),
        _contents_entry(f"firmware-tlora-v2-1-1_6-{build}.bin", size=1_180_000),
        _contents_entry(f"firmware-t1000-e-{build}.bin", size=1_220_000),
        # Helper scripts (build-agnostic; selected only when a pattern matches).
        _contents_entry("device-install.sh", size=12_000),
        _contents_entry("device-update.sh", size=10_000),
        _contents_entry("device-install.bat", size=8_000),
        _contents_entry("device-update.bat", size=7_000),
        # BLE OTA blobs (selected by 'bleota' pattern).
        _contents_entry("bleota-c3.bin", size=480_000),
        # ESP32 OTA helpers (selected by 'mt-' pattern).
        _contents_entry("mt-esp32-ota.bin", size=400_000),
        _contents_entry("mt-esp32s3-ota.bin", size=410_000),
        # LittleFS images (selected by 'littlefs-' pattern).
        _contents_entry(f"littlefs-heltec-v3-{build}.bin", size=300_000),
        # Release notes — never auto-included.
        _contents_entry("release_notes.md", size=5_000),
        # Stale generation entry (different build token) — always excluded.
        # Includes a stale ELF alongside the stale UF2 to confirm the build-
        # aware stale-token rejection covers the ELF family too.
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.uf2", size=485_000),
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.elf", size=2_380_000),
    ]


# ==================================================================
# Fixtures
# ==================================================================


@pytest.fixture
def cache_manager(tmp_path):
    """Real CacheManager backed by tmp_path for file I/O."""
    return CacheManager(cache_dir=str(tmp_path / "cache"))


@pytest.fixture
def mock_cache_manager(tmp_path):
    """Mock CacheManager for API-call verification (no real I/O)."""
    mock = Mock(spec=CacheManager)
    mock.cache_dir = str(tmp_path / "cache")
    mock.get_cache_file_path.side_effect = lambda file_name: os.path.join(
        mock.cache_dir, file_name
    )
    return mock


def _make_config(tmp_path, **overrides) -> dict:
    """Build a firmware config with nightlies enabled by default.

    Selection uses ``EXTRACT_PATTERNS`` (the same extraction-pattern matcher
    used by repository prereleases) with representative excludes for the
    live flat direct-file listing. ``SELECTED_FIRMWARE_ASSETS`` is the stable
    archive key and is NOT used for nightly direct files.
    """
    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "SAVE_FIRMWARE": True,
        "CHECK_FIRMWARE_NIGHTLIES": True,
        "EXTRACT_PATTERNS": ["rak4631-"],
        "SELECTED_PRERELEASE_ASSETS": [],
        "EXCLUDE_PATTERNS": ["*.hex", "*rak4631_*"],
        "FIRMWARE_VERSIONS_TO_KEEP": 2,
        "ADD_CHANNEL_SUFFIXES_TO_DIRECTORIES": False,
        "FILTER_REVOKED_RELEASES": False,
    }
    config.update(overrides)
    return config


def _seed_device_patterns(dl: FirmwareReleaseDownloader) -> FirmwareReleaseDownloader:
    """Pre-seed the downloader's device_manager with fallback patterns.

    The shared extraction matcher calls ``device_manager.is_device_pattern``,
    which would otherwise lazily fetch from the Meshtastic device API. The
    conftest blocks network access, so seed the in-memory cache with the
    built-in fallback patterns (which include ``rak4631``, ``tbeam``, etc.)
    to keep selection tests hermetic.
    """
    from fetchtastic.device_hardware import FALLBACK_DEVICE_PATTERNS

    dl.device_manager._device_patterns = set(FALLBACK_DEVICE_PATTERNS)
    dl.device_manager._last_fetch_time = float("inf")
    return dl


@pytest.fixture
def downloader(tmp_path, cache_manager):
    """FirmwareReleaseDownloader with nightlies enabled and real cache."""
    config = _make_config(tmp_path)
    return _seed_device_patterns(FirmwareReleaseDownloader(config, cache_manager))


@pytest.fixture
def downloader_disabled(tmp_path, cache_manager):
    """FirmwareReleaseDownloader with nightlies explicitly disabled."""
    config = _make_config(tmp_path, CHECK_FIRMWARE_NIGHTLIES=False)
    return _seed_device_patterns(FirmwareReleaseDownloader(config, cache_manager))


@pytest.fixture
def downloader_absent(tmp_path, cache_manager):
    """FirmwareReleaseDownloader with CHECK_FIRMWARE_NIGHTLIES absent from config."""
    config = _make_config(tmp_path)
    del config["CHECK_FIRMWARE_NIGHTLIES"]
    return _seed_device_patterns(FirmwareReleaseDownloader(config, cache_manager))


# ==================================================================
# 1. Default-Disabled: no API calls, no files, no tracking
# ==================================================================


def test_default_check_firmware_nightlies_is_false():
    """The default for CHECK_FIRMWARE_NIGHTLIES must be False (opt-in)."""
    _require_constant("DEFAULT_CHECK_FIRMWARE_NIGHTLIES", False)


def test_disabled_no_api_calls(downloader_disabled, mock_cache_manager):
    """When disabled, fetch_firmware_nightlies must not hit the network."""
    downloader_disabled.cache_manager = mock_cache_manager
    fetch = _require_method(downloader_disabled, "fetch_firmware_nightlies")
    result = fetch()
    assert result == []
    # No manifest fetches when disabled.
    mock_cache_manager.get_nightly_index.assert_not_called()
    mock_cache_manager.get_nightly_release_manifest.assert_not_called()
    mock_cache_manager.get_nightly_target_manifest.assert_not_called()


def test_absent_config_defaults_false_no_side_effects(downloader_absent, tmp_path):
    """Absent CHECK_FIRMWARE_NIGHTLIES must default to False with no side effects."""
    fetch = _require_method(downloader_absent, "fetch_firmware_nightlies")
    result = fetch()
    assert result == []
    # No nightlies directory created.
    nightly_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    assert not nightly_dir.exists()
    # No tracking file written.
    tracking = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    if tracking is not None:
        assert not (tmp_path / "cache" / tracking).exists()


def test_disabled_does_not_download(downloader_disabled):
    """should_download_nightly must return False when disabled."""
    should = _require_method(downloader_disabled, "should_download_nightly")
    assert should(BUILD_2_8_0) is False


def test_disabled_does_not_process(downloader_disabled):
    """should_process_nightly must return False when disabled."""
    should = _require_method(downloader_disabled, "should_process_nightly")
    entries = _make_nightly_listing()
    assert should(entries, BUILD_2_8_0) is False


# ==================================================================
# 2. Live-Shaped Flat Listing with Release Manifest
# ==================================================================


def test_fetch_firmware_nightlies_returns_flat_listing(
    downloader, mock_cache_manager, caplog
):
    """fetch_firmware_nightlies walks the nightly manifest chain and returns flat entries."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    import logging as _logging

    with caplog.at_level(_logging.INFO, logger="fetchtastic"):
        entries = fetch()
    # INFO users must see the nightly scan header (build + manifest count);
    # the per-target manifest work below it stays debug-only.
    header_records = [
        r
        for r in caplog.records
        if r.levelno == _logging.INFO and "Checking firmware-nightly" in r.getMessage()
    ]
    assert len(header_records) == 1
    assert BUILD_2_8_0 in header_records[0].getMessage()
    assert (
        f"({len(release_body['targets'])} board manifests)"
        in header_records[0].getMessage()
    )
    assert isinstance(entries, list)
    # Every entry has the GitHub Contents shape the rest of the pipeline expects.
    for entry in entries:
        assert "name" in entry
        assert "download_url" in entry
        assert entry.get("type") == "file"
    # Release manifest is included alongside the device files.
    names = [e["name"] for e in entries]
    assert _release_manifest_name() in names
    # Synthetic flasher-helper entries (device-install/device-update as .sh
    # and .bat) are also included so the selector can pick them up via a
    # ``device-`` pattern. Pinned to the index.json commit SHA.
    from fetchtastic.constants import FIRMWARE_NIGHTLY_HELPER_SCRIPTS

    assert all(name in names for name in FIRMWARE_NIGHTLY_HELPER_SCRIPTS)
    # Per-device *.mt.json manifests are also included as downloadable
    # nightly assets (one per target in the release manifest).
    target_manifest_names = {
        f"firmware-{target['board']}-{BUILD_2_8_0}.mt.json"
        for target in release_body["targets"]
    }
    assert target_manifest_names <= {entry["name"] for entry in entries}
    # Every target-manifest file that is actually published at the nightly
    # bucket root is present. Debug ELFs are inventory-only in the manifest.
    expected_file_count = sum(
        sum(
            not item["name"].lower().endswith(".elf")
            for item in target_bodies[f"{t['board']}-{BUILD_2_8_0}"]["files"]
        )
        for t in release_body["targets"]
    )
    assert len(entries) == (
        expected_file_count
        + 1  # release manifest
        + len(release_body["targets"])  # one .mt.json per target
        + len(FIRMWARE_NIGHTLY_HELPER_SCRIPTS)
    )


def test_fetch_firmware_nightlies_queries_nightly_manifests(
    downloader, mock_cache_manager
):
    """fetch_firmware_nightlies must drive the manifest chain with force_refresh."""
    # Use a valid non-empty index so the release-manifest fetch is reached.
    mock_cache_manager.get_nightly_index = Mock(return_value=_make_nightly_index_body())
    mock_cache_manager.get_nightly_release_manifest = Mock(
        return_value=_make_nightly_release_body()
    )
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value={"version": BUILD_2_8_0, "files": []}
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    fetch()

    # Index and release manifest are both fetched with force_refresh=True so
    # the in-place upstream replacement is observed each enabled check.
    mock_cache_manager.get_nightly_index.assert_called_once()
    assert (
        mock_cache_manager.get_nightly_index.call_args.kwargs["force_refresh"] is True
    )
    mock_cache_manager.get_nightly_release_manifest.assert_called_once_with(
        BUILD_2_8_0, force_refresh=True
    )
    target_calls = mock_cache_manager.get_nightly_target_manifest.call_args_list
    assert target_calls
    assert all(
        call.kwargs.get("force_refresh", False) is False for call in target_calls
    )
    assert len({id(call.kwargs["session"]) for call in target_calls}) == 1


def test_listing_contains_release_manifest(downloader, mock_cache_manager):
    """The flat listing must include the release manifest firmware-<build-id>.json."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    names = [e["name"] for e in entries]
    assert _release_manifest_name() in names


def test_fetch_firmware_nightlies_returns_empty_when_index_is_empty(
    downloader, mock_cache_manager
):
    """404 / empty index -> empty listing (no candidate published yet)."""
    mock_cache_manager.get_nightly_index = Mock(return_value={})
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value={})
    mock_cache_manager.get_nightly_target_manifest = Mock(return_value={})
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    assert entries == []
    mock_cache_manager.get_nightly_release_manifest.assert_not_called()
    mock_cache_manager.get_nightly_target_manifest.assert_not_called()


def test_fetch_firmware_nightlies_raises_on_malformed_index(
    downloader, mock_cache_manager
):
    """Non-dict or missing 'version' index -> ValueError (CHECK_FAILED in orchestrator)."""
    mock_cache_manager.get_nightly_index = Mock(return_value={"unexpected": "shape"})
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value={})
    mock_cache_manager.get_nightly_target_manifest = Mock(return_value={})
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    with pytest.raises(ValueError):
        fetch()


def test_fetch_firmware_nightlies_records_md5_on_entries(
    downloader, mock_cache_manager
):
    """Per-target manifest carries md5/bytes; entries record both."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()

    target = release_body["targets"][0]
    sample_file = target_bodies[f"{target['board']}-{BUILD_2_8_0}"]["files"][0]
    by_name = {e["name"]: e for e in entries}
    assert sample_file["name"] in by_name
    file_entry = by_name[sample_file["name"]]
    assert file_entry["expected_md5"] == sample_file["md5"].lower()
    assert file_entry["size"] == sample_file["bytes"]
    assert file_entry["download_url"] == f"{NIGHTLY_BASE}/{sample_file['name']}"
    assert file_entry["nightly_target_id"] == f"{target['board']}-{BUILD_2_8_0}"


def test_fetch_firmware_nightlies_omits_unpublished_elf_outputs(
    downloader, mock_cache_manager
):
    """Manifest-listed debug ELFs are not exposed as nightly download URLs."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body(boards=("rak4631",))
    target_bodies = _make_nightly_target_bodies(boards=("rak4631",))

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    entries = downloader.fetch_firmware_nightlies()
    names = {entry["name"] for entry in entries}

    assert f"firmware-rak4631-{BUILD_2_8_0}.elf" not in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.mt.json" in names


# --- Synthetic flasher helpers (device-install/device-update .sh + .bat) ---


def test_fetch_firmware_nightlies_appends_helper_scripts_pinned_to_commit(
    downloader, mock_cache_manager
):
    """Helper-script entries are appended, pinned to the index.json commit."""
    from fetchtastic.constants import (
        FIRMWARE_NIGHTLY_HELPER_BASE_URL,
        FIRMWARE_NIGHTLY_HELPER_SCRIPTS,
    )

    index_body = _make_nightly_index_body()
    index_body["commit"] = "0becda3017e4a1fba6201ebbd7aeccf9201aa7c5"
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()

    by_name = {e["name"]: e for e in entries}
    for script_name in FIRMWARE_NIGHTLY_HELPER_SCRIPTS:
        assert script_name in by_name, f"{script_name} missing from listing"
        entry = by_name[script_name]
        # URL is pinned to the firmware repo's commit SHA.
        assert entry["download_url"] == (
            f"{FIRMWARE_NIGHTLY_HELPER_BASE_URL}/"
            f"{index_body['commit']}/bin/{script_name}"
        )
        assert entry["type"] == "file"
        # No MD5 from upstream raw.githubusercontent.com; the download
        # verifier relies on the local SHA-256 sidecar instead.
        assert "expected_md5" not in entry
        assert entry["size"] is None


@pytest.mark.parametrize("bad_commit", [None, "", "not-a-sha", "abc"])
def test_fetch_firmware_nightlies_omits_helpers_when_commit_missing_or_malformed(
    downloader, mock_cache_manager, bad_commit
):
    """When index.json has no usable commit, helpers are omitted (not fetched stale)."""
    from fetchtastic.constants import FIRMWARE_NIGHTLY_HELPER_SCRIPTS

    index_body = _make_nightly_index_body()
    index_body["commit"] = bad_commit
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager = Mock(spec=CacheManager)
    mock_cache_manager.cache_dir = downloader.cache_manager.cache_dir
    mock_cache_manager.get_cache_file_path.side_effect = lambda file_name: os.path.join(
        mock_cache_manager.cache_dir, file_name
    )
    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    entries = downloader.fetch_firmware_nightlies()
    names = {e["name"] for e in entries}
    for script_name in FIRMWARE_NIGHTLY_HELPER_SCRIPTS:
        assert (
            script_name not in names
        ), f"{script_name} should be omitted when commit is {bad_commit!r}"


def test_helper_scripts_selected_by_device_pattern(downloader, mock_cache_manager):
    """Helper-script entries are picked up by the selector when EXTRACT_PATTERNS includes 'device-'."""
    from fetchtastic.constants import FIRMWARE_NIGHTLY_HELPER_SCRIPTS

    index_body = _make_nightly_index_body()
    index_body["commit"] = "0becda3017e4a1fba6201ebbd7aeccf9201aa7c5"
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager
    downloader.config["EXTRACT_PATTERNS"] = ["device-"]

    entries = downloader.fetch_firmware_nightlies()
    build_id = downloader.get_nightly_build_id(entries)
    selected = downloader.get_selected_nightly_assets(entries, build_id)

    selected_names = {e["name"] for e in selected}
    for script_name in FIRMWARE_NIGHTLY_HELPER_SCRIPTS:
        assert (
            script_name in selected_names
        ), f"{script_name} not selected by 'device-' pattern; got {sorted(selected_names)}"


def test_helper_scripts_omitted_from_selection_without_device_pattern(
    downloader, mock_cache_manager
):
    """Without a 'device-' pattern, helpers aren't auto-included even when present."""
    from fetchtastic.constants import FIRMWARE_NIGHTLY_HELPER_SCRIPTS

    # Default fixture's EXTRACT_PATTERNS is ['rak4631-'], which doesn't match
    index_body = _make_nightly_index_body()
    index_body["commit"] = "0becda3017e4a1fba6201ebbd7aeccf9201aa7c5"
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    entries = downloader.fetch_firmware_nightlies()
    build_id = downloader.get_nightly_build_id(entries)
    selected = downloader.get_selected_nightly_assets(entries, build_id)

    selected_names = {e["name"] for e in selected}
    for script_name in FIRMWARE_NIGHTLY_HELPER_SCRIPTS:
        assert script_name not in selected_names


def test_fetch_firmware_nightlies_skips_target_missing_board(
    downloader, mock_cache_manager
):
    """A malformed target entry is skipped; the remaining variants still process."""
    index_body = _make_nightly_index_body()
    release_body = {
        "version": BUILD_2_8_0,
        "targets": [{"board": "tbeam", "platform": "esp32"}, {"platform": "esp32"}],
    }
    target_bodies = _make_nightly_target_bodies()
    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    names = [e["name"] for e in entries]
    assert f"firmware-tbeam-{BUILD_2_8_0}.mt.json" in names
    # The malformed target contributed nothing.
    assert not any(name.startswith("firmware-None") for name in names)


def test_fetch_firmware_nightlies_skips_missing_target_manifest(
    downloader, mock_cache_manager
):
    """One variant's manifest 404 must skip that variant, not fail the run."""
    index_body = _make_nightly_index_body()
    # Use a board set that includes the missing variant.
    release_body = _make_nightly_release_body(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )
    target_bodies = _make_nightly_target_bodies(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )

    def _target_manifest(target_id, **_):
        # xiao board has no manifest published ({} is the 404 sentinel).
        if target_id.startswith("xiao_nrf54l15_lr2021-"):
            return {}
        return target_bodies[target_id]

    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(side_effect=_target_manifest)
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    names = [e["name"] for e in entries]
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.mt.json" in names
    # Nothing from the missing variant.
    assert not any("xiao_nrf54l15_lr2021" in name for name in names)


def test_missing_target_manifest_warns_once_per_target(downloader, caplog):
    """A permanently absent manifest warns on its first run, debug afterwards."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )
    target_bodies = _make_nightly_target_bodies(boards=("rak4631",))

    def _target_manifest(target_id, **_):
        if target_id.startswith("xiao_nrf54l15_lr2021-"):
            return {}
        return target_bodies[target_id]

    downloader.cache_manager.get_nightly_index = Mock(return_value=index_body)
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=release_body
    )
    downloader.cache_manager.get_nightly_target_manifest = Mock(
        side_effect=_target_manifest
    )

    fetch = _require_method(downloader, "fetch_firmware_nightlies")

    with caplog.at_level(logging.DEBUG, logger="fetchtastic"):
        fetch()
    assert any(
        record.levelno == logging.WARNING
        and "target manifest missing" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        record.levelno == logging.WARNING
        and "missing or malformed manifests" in record.getMessage()
        for record in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="fetchtastic"):
        fetch()
    assert not any(
        record.levelno == logging.WARNING
        and "target manifest missing" in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelno == logging.WARNING
        and "missing or malformed manifests" in record.getMessage()
        for record in caplog.records
    )
    assert any("still missing" in record.getMessage() for record in caplog.records)


def test_missing_target_manifest_backfill_clears_recorded_absence(downloader):
    """A manifest that appears again removes the recorded absence."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )
    target_bodies = _make_nightly_target_bodies(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )

    downloader.cache_manager.get_nightly_index = Mock(return_value=index_body)
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=release_body
    )
    downloader.cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: (
            {}
            if target_id.startswith("xiao_nrf54l15_lr2021-")
            else target_bodies[target_id]
        )
    )

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    fetch()
    state_path = downloader.cache_manager.get_cache_file_path(
        constants.FIRMWARE_NIGHTLY_MISSING_MANIFESTS_JSON_FILE
    )
    recorded = downloader.cache_manager.read_json(state_path)
    assert recorded is not None
    assert any(
        target_id.startswith("xiao_nrf54l15_lr2021")
        for target_id in recorded["targets"]
    )

    downloader.cache_manager.get_nightly_target_manifest.side_effect = (
        lambda target_id, **_: target_bodies[target_id]
    )
    fetch()

    cleared = downloader.cache_manager.read_json(state_path)
    assert cleared is not None
    assert not any(
        target_id.startswith("xiao_nrf54l15_lr2021") for target_id in cleared["targets"]
    )


def test_all_target_manifests_absent_still_persists_state(downloader):
    """Persistence survives the not-yet-published early return."""
    downloader.cache_manager.get_nightly_index = Mock(
        return_value=_make_nightly_index_body()
    )
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=_make_nightly_release_body(boards=("rak4631", "tbeam"))
    )
    downloader.cache_manager.get_nightly_target_manifest = Mock(return_value={})

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    assert fetch() == []

    state_path = downloader.cache_manager.get_cache_file_path(
        constants.FIRMWARE_NIGHTLY_MISSING_MANIFESTS_JSON_FILE
    )
    recorded = downloader.cache_manager.read_json(state_path)
    assert recorded is not None
    assert set(recorded["targets"]) == {
        f"rak4631-{BUILD_2_8_0}",
        f"tbeam-{BUILD_2_8_0}",
    }


def test_stale_missing_manifest_entry_pruned_without_new_absences(downloader):
    """The absence record is pruned even when a run records no new absence."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )
    target_bodies = _make_nightly_target_bodies(boards=("rak4631",))
    stale_target_id = f"xiao_nrf54l15_lr2021-{BUILD_2_8_0}"

    state_path = downloader.cache_manager.get_cache_file_path(
        constants.FIRMWARE_NIGHTLY_MISSING_MANIFESTS_JSON_FILE
    )
    downloader.cache_manager.atomic_write_json(
        state_path,
        {"targets": {stale_target_id: time.time() - 31 * 86400}},
    )

    downloader.cache_manager.get_nightly_index = Mock(return_value=index_body)
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=release_body
    )
    downloader.cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: (
            {}
            if target_id.startswith("xiao_nrf54l15_lr2021-")
            else target_bodies[target_id]
        )
    )

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    # The run itself is unchanged: one good variant, one known-absent skip.
    assert any(f"firmware-rak4631-{BUILD_2_8_0}.uf2" in e["name"] for e in entries)

    recorded = downloader.cache_manager.read_json(state_path)
    assert recorded is not None
    assert stale_target_id not in recorded["targets"]


def test_fetch_firmware_nightlies_skips_target_manifest_fetch_error(
    downloader, mock_cache_manager
):
    """A per-target transport failure skips only that variant."""
    release_body = _make_nightly_release_body(boards=("rak4631", "tbeam"))
    target_bodies = _make_nightly_target_bodies(boards=("rak4631", "tbeam"))

    def _target_manifest(target_id, **_):
        if target_id.startswith("tbeam-"):
            raise requests.Timeout("target manifest timed out")
        return target_bodies[target_id]

    mock_cache_manager.get_nightly_index = Mock(return_value=_make_nightly_index_body())
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(side_effect=_target_manifest)
    downloader.cache_manager = mock_cache_manager

    entries = downloader.fetch_firmware_nightlies()
    names = [entry["name"] for entry in entries]
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert not any("tbeam" in name for name in names)


def test_fetch_firmware_nightlies_skips_empty_files_target(
    downloader, mock_cache_manager
):
    """A target manifest with no payload files contributes nothing."""
    release_body = _make_nightly_release_body(boards=("rak4631", "tbeam"))
    target_bodies = _make_nightly_target_bodies(boards=("rak4631", "tbeam"))
    target_bodies[f"tbeam-{BUILD_2_8_0}"] = {
        "version": BUILD_2_8_0,
        "files": [],
    }
    mock_cache_manager.get_nightly_index = Mock(return_value=_make_nightly_index_body())
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    entries = downloader.fetch_firmware_nightlies()
    names = [entry["name"] for entry in entries]
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert f"firmware-tbeam-{BUILD_2_8_0}.mt.json" not in names


def test_fetch_firmware_nightlies_empty_when_only_unpublished_payloads_exist(
    downloader, mock_cache_manager
):
    """Synthetic manifests alone must never make a nightly finalizable."""
    release_body = _make_nightly_release_body(boards=("tbeam",))
    target_body = {
        "version": BUILD_2_8_0,
        "files": [
            {
                "name": f"firmware-tbeam-{BUILD_2_8_0}.elf",
                "md5": "a" * 32,
                "bytes": 123,
            }
        ],
    }
    mock_cache_manager.get_nightly_index = Mock(return_value=_make_nightly_index_body())
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(return_value=target_body)
    downloader.cache_manager = mock_cache_manager

    assert downloader.fetch_firmware_nightlies() == []


def test_fetch_firmware_nightlies_empty_when_all_target_manifests_missing(
    downloader, mock_cache_manager
):
    """Every variant manifest absent -> not-yet-published ([]), not an error."""
    mock_cache_manager.get_nightly_index = Mock(return_value=_make_nightly_index_body())
    mock_cache_manager.get_nightly_release_manifest = Mock(
        return_value=_make_nightly_release_body()
    )
    mock_cache_manager.get_nightly_target_manifest = Mock(return_value={})
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    assert fetch() == []


def test_fetch_firmware_nightlies_skips_malformed_target_files(
    downloader, mock_cache_manager
):
    """A variant whose manifest has a malformed files list is skipped whole."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()
    target_bodies[f"tbeam-{BUILD_2_8_0}"] = {
        "version": BUILD_2_8_0,
        "files": "not-a-list",
    }
    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    names = [e["name"] for e in entries]
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    # The malformed variant contributed neither its manifest nor its files.
    assert not any("tbeam" in name for name in names)


def test_fetch_firmware_nightlies_skips_invalid_file_entry(
    downloader, mock_cache_manager
):
    """A variant with an invalid file entry is skipped whole (no partial sets)."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()
    target_bodies[f"tbeam-{BUILD_2_8_0}"] = {
        "version": BUILD_2_8_0,
        "files": [{"name": 42}],
    }
    mock_cache_manager.get_nightly_index = Mock(return_value=index_body)
    mock_cache_manager.get_nightly_release_manifest = Mock(return_value=release_body)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager

    fetch = _require_method(downloader, "fetch_firmware_nightlies")
    entries = fetch()
    names = [e["name"] for e in entries]
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert not any("tbeam" in name for name in names)


def test_get_nightly_build_id_extracts_from_manifest(downloader, mock_cache_manager):
    """get_nightly_build_id finds the release manifest and returns its build-id."""
    listing = _make_nightly_listing()
    mock_cache_manager.get_repo_contents = Mock(return_value=listing)
    downloader.cache_manager = mock_cache_manager

    get_build = _require_method(downloader, "get_nightly_build_id")
    build_id = get_build(listing)
    assert build_id == BUILD_2_8_0


def test_get_nightly_build_id_none_when_no_manifest(downloader):
    """get_nightly_build_id raises ValueError for a nonempty listing with no manifest."""
    listing = [
        _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip"),
        _contents_entry("device-install.sh"),
    ]
    get_build = _require_method(downloader, "get_nightly_build_id")
    with pytest.raises(ValueError, match="no release-level manifest"):
        get_build(listing)


# ==================================================================
# 3. Build-ID Parsing and Rejection of Device Manifests
# ==================================================================


def test_parse_nightly_build_id_from_release_manifest(downloader):
    """parse_nightly_build_id extracts 2.8.0.f52e2ea from firmware-2.8.0.f52e2ea.json."""
    parse = _require_method(downloader, "parse_nightly_build_id")
    assert parse(MANIFEST_2_8_0) == BUILD_2_8_0


def test_parse_nightly_build_id_rejects_device_manifest(downloader):
    """Per-device manifests (.mt.json) must be rejected by build-id parsing."""
    parse = _require_method(downloader, "parse_nightly_build_id")
    device_manifest = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    assert parse(device_manifest) is None


def test_parse_nightly_build_id_rejects_zip(downloader):
    """Firmware zip archives must not yield a build-id."""
    parse = _require_method(downloader, "parse_nightly_build_id")
    assert parse(f"firmware-rak4631-{BUILD_2_8_0}.zip") is None


def test_parse_nightly_build_id_rejects_non_firmware(downloader):
    """Non-firmware-prefixed files must not yield a build-id."""
    parse = _require_method(downloader, "parse_nightly_build_id")
    assert parse("device-install.sh") is None
    assert parse("device-install.bat") is None
    assert parse("device-update.bat") is None
    assert parse("bleota.bin") is None
    assert parse("config.json") is None


def test_parse_nightly_build_id_case_insensitive(downloader):
    """Build-id parsing must be case-insensitive on the filename."""
    parse = _require_method(downloader, "parse_nightly_build_id")
    assert parse("FIRMWARE-2.8.0.f52e2ea.json") == BUILD_2_8_0


def test_parse_nightly_build_id_different_build():
    """parse_nightly_build_id works for a different build identity."""
    # Use the class directly — implemented as a static method.
    parse = getattr(FirmwareReleaseDownloader, "parse_nightly_build_id", None)
    assert callable(parse), f"parse_nightly_build_id missing — {_NOT_IMPL}"
    assert parse("firmware-2.7.20.abcdef0.json") == "2.7.20.abcdef0"


# ==================================================================
# 4. Selected Assets Use EXTRACT_PATTERNS (direct-file extraction)
# ==================================================================


def test_get_selected_nightly_assets_uses_extract_patterns(
    downloader, mock_cache_manager
):
    """Nightly selection reads EXTRACT_PATTERNS (extraction patterns)."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    # Must include the rak4631 direct files but not other devices.
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert not any("tbeam" in n for n in names)


def test_get_selected_nightly_assets_ignores_dead_keys(downloader):
    """SELECTED_FIRMWARE_ASSETS / SELECTED_NIGHTLY_ASSETS are NOT consulted."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    # Dead keys set to a different device — must be ignored.
    downloader.config["SELECTED_FIRMWARE_ASSETS"] = ["tbeam"]
    downloader.config["SELECTED_NIGHTLY_ASSETS"] = ["heltec"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert not any("tbeam" in n for n in names)
    assert not any("heltec" in n for n in names)


def test_get_selected_nightly_assets_includes_release_manifest(downloader):
    """The release manifest must always be selected regardless of patterns."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert MANIFEST_2_8_0 in names


def test_get_selected_nightly_assets_respects_exclude_patterns(downloader):
    """EXCLUDE_PATTERNS must remove matching entries from the selection."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["EXCLUDE_PATTERNS"] = ["*.uf2"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    # The manifest survives; the rak4631 .uf2 is excluded.
    assert MANIFEST_2_8_0 in names
    assert not any(n.endswith(".uf2") for n in names)


def test_get_selected_nightly_assets_empty_when_no_match(downloader):
    """Non-matching patterns fail closed — manifest-only is never returned.

    When patterns match no device file (or no eligible non-release file
    survives exclude/stale/type filtering), the selection is empty so the
    orchestrator surfaces ``CHECK_FAILED`` and never finalizes a
    manifest-only transaction.
    """
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["nonexistent-device-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    # Fail-closed: no eligible non-release file ⇒ empty selection.
    assert selected == []


def test_get_selected_nightly_assets_canonical_key_excludes_unrelated_devices(
    downloader,
):
    """Direct-file fixture: EXTRACT_PATTERNS selects only the matched device.

    The listing includes direct files for rak4631, tbeam, heltec-v3,
    tlora-v2-1-1_6, and t1000-e (all under the same build). With
    EXTRACT_PATTERNS=['rak4631-'] only rak4631 direct files and the
    release manifest are selected — no unrelated device files, no
    helper scripts, no BLE OTA blobs, no LittleFS images.
    """
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    # The rak4631 .uf2 and the release manifest are selected.
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert MANIFEST_2_8_0 in names

    # No unrelated device files, scripts, blobs, or LittleFS images.
    assert not any("tbeam" in n for n in names)
    assert not any("heltec" in n for n in names)
    assert not any("tlora" in n for n in names)
    assert not any("t1000" in n for n in names)
    assert not any(n.endswith(".sh") for n in names)
    assert not any(n.startswith("bleota") for n in names)
    assert not any(n.startswith("mt-esp32") for n in names)
    assert not any(n.startswith("littlefs") for n in names)


# ==================================================================
# 5. Dedicated firmware/nightlies/<build>/ Storage
# ==================================================================


def test_nightly_base_dir_under_firmware(downloader, tmp_path):
    """_ensure_nightly_base_dir creates firmware/nightlies/ and returns its path."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    ensure = _require_method(downloader, "_ensure_nightly_base_dir")
    result = ensure()
    expected = str(tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name)
    assert result == expected
    assert os.path.isdir(result)


def test_resolve_nightly_dir_includes_build_id(downloader, tmp_path):
    """_resolve_nightly_dir returns firmware/nightlies/<build>/."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    resolve = _require_method(downloader, "_resolve_nightly_dir")
    result = resolve(BUILD_2_8_0)
    expected = str(
        tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name / BUILD_2_8_0
    )
    assert result == expected
    assert os.path.isdir(result)


def test_get_nightly_target_path(downloader, tmp_path):
    """get_nightly_target_path places files under firmware/nightlies/<build>/."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    get_path = _require_method(downloader, "get_nightly_target_path")
    result = get_path(BUILD_2_8_0, "firmware-rak4631-2.8.0.f52e2ea.zip")
    expected = str(
        tmp_path
        / "downloads"
        / FIRMWARE_DIR_NAME
        / nightly_dir_name
        / BUILD_2_8_0
        / "firmware-rak4631-2.8.0.f52e2ea.zip"
    )
    assert result == expected


def test_get_nightly_target_path_create_flag(downloader, tmp_path):
    """get_nightly_target_path with create=True makes the build directory."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    get_path = _require_method(downloader, "get_nightly_target_path")
    get_path(BUILD_2_8_0, "test.bin", create=True)
    build_dir = (
        tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name / BUILD_2_8_0
    )
    assert build_dir.is_dir()


def test_nightly_storage_separate_from_prerelease(downloader, tmp_path):
    """Nightly storage must be under firmware/nightlies/, not firmware/prerelease/."""
    resolve = _require_method(downloader, "_resolve_nightly_dir")
    nightly_path = resolve(BUILD_2_8_0)
    assert FIRMWARE_PRERELEASES_DIR_NAME not in nightly_path
    assert "nightlies" in nightly_path


# ==================================================================
# 6. Identity-Changed Downloads
# ==================================================================


def test_should_download_nightly_new_build(downloader):
    """A new build-id (not tracked) must trigger a download."""
    should = _require_method(downloader, "should_download_nightly")
    assert should(BUILD_2_8_0) is True


def test_should_download_nightly_changed_build(downloader, cache_manager):
    """When the tracked build-id differs, must download the new one."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": "2.7.20.abcdef0"}))

    should = _require_method(downloader, "should_download_nightly")
    # Use build-id inequality, not hash ordering.
    assert should(BUILD_2_8_0) is True
    assert should("2.7.20.abcdef0") is False


def test_should_process_nightly_identity_changed(downloader, cache_manager):
    """should_process_nightly returns True when build-id differs from tracked."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": "2.7.20.abcdef0"}))

    entries = _make_nightly_listing()
    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


# ==================================================================
# 7. Same Identity Complete — Skip
# ==================================================================


def test_should_process_nightly_same_identity_complete_skips(downloader, cache_manager):
    """Same build-id tracked and all selected assets fully valid → must NOT process."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    # Write all selected assets as fully valid (real zip/manifest + hash) so
    # _validate_nightly_asset passes on the skip path.
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    for entry in selected:
        _write_valid_nightly_asset(downloader, BUILD_2_8_0, entry)

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is False


def test_is_nightly_complete_when_all_present(downloader):
    """is_nightly_complete returns True when all selected assets are present."""
    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    get_path = _require_method(downloader, "get_nightly_target_path")
    for entry in selected:
        target = get_path(BUILD_2_8_0, entry["name"], create=True)
        Path(target).write_bytes(b"x" * entry.get("size", 1))

    is_complete = _require_method(downloader, "is_nightly_complete")
    assert is_complete(BUILD_2_8_0) is True


def test_is_nightly_complete_false_when_missing(downloader):
    """is_nightly_complete returns False when selected assets are missing."""
    is_complete = _require_method(downloader, "is_nightly_complete")
    assert is_complete(BUILD_2_8_0) is False


# ==================================================================
# 8. Same Identity Incomplete — Backfill
# ==================================================================


def test_should_process_nightly_same_identity_incomplete_backfills(
    downloader, cache_manager
):
    """Same build-id tracked but files missing → must process for backfill."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    # Do NOT write any files — the build is incomplete.
    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


def test_should_process_nightly_partial_files_backfills(downloader, cache_manager):
    """Same build-id, some files present but not all → must process for backfill."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    get_path = _require_method(downloader, "get_nightly_target_path")
    # Write only the first selected asset — leave the rest missing.
    if selected:
        target = get_path(BUILD_2_8_0, selected[0]["name"], create=True)
        Path(target).write_bytes(b"x" * selected[0].get("size", 1))

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


# ==================================================================
# 9. Transactional Tracking / Latest Pointer (all assets must succeed)
# ==================================================================


def test_update_nightly_tracking_writes_json(downloader, cache_manager):
    """update_nightly_tracking writes build_id to the tracking JSON file."""
    tracking_file = getattr(constants, "LATEST_FIRMWARE_NIGHTLY_JSON_FILE", None)
    assert (
        tracking_file is not None
    ), f"LATEST_FIRMWARE_NIGHTLY_JSON_FILE missing — {_NOT_IMPL}"
    tracking_path = cache_manager.get_cache_file_path(tracking_file)

    update = _require_method(downloader, "update_nightly_tracking")
    assert update(BUILD_2_8_0) is True

    data = json.loads(Path(tracking_path).read_text())
    assert data["build_id"] == BUILD_2_8_0
    assert "last_updated" in data


def test_orch_nightly_all_success_tracks_and_updates_latest(tmp_path, cache_manager):
    """All selected assets succeed → tracking written once, latest pointer updated."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)

    listing = _make_nightly_listing()
    # Mock the nightly methods on the firmware downloader.
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    selected = [listing[0], listing[4]]  # manifest + rak4631 zip
    fd.get_selected_nightly_assets = Mock(return_value=selected)
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        return_value=DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "x.bin"),
            download_url="http://x",
            file_size=1,
            file_type=file_type,
        )
    )
    # Finalization re-validates on disk before tracking. The validator is a
    # firmware-level collaborator with its own tests; mock it here so this
    # orchestrator-level contract test stays focused on finalization gating.
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x.bin"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    # The orchestrator must have a nightly seam.
    assert hasattr(
        orch, "_process_firmware_nightlies"
    ), f"DownloadOrchestrator._process_firmware_nightlies missing — {_NOT_IMPL}"
    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_called_once_with(BUILD_2_8_0)
    fd.cleanup_superseded_nightlies.assert_called_once_with(BUILD_2_8_0)
    fd.update_latest_pointer_for_nightly.assert_called_once_with(BUILD_2_8_0)
    # Run-scoped build-id must be set after a fully finalized transaction.
    assert orch.latest_firmware_nightly_build_id == BUILD_2_8_0


def test_orch_nightly_partial_failure_no_track_no_cleanup(tmp_path, cache_manager):
    """Mixed success/failure → no tracking, no cleanup, no latest pointer."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)

    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    asset1, asset2 = listing[0], listing[4]
    fd.get_selected_nightly_assets = Mock(return_value=[asset1, asset2])
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        side_effect=[
            DownloadResult(
                success=True,
                release_tag=BUILD_2_8_0,
                file_path=str(tmp_path / "a.bin"),
                download_url="http://x",
                file_size=1,
                file_type=file_type,
            ),
            DownloadResult(
                success=False,
                release_tag=BUILD_2_8_0,
                file_path=str(tmp_path / "b.bin"),
                download_url="http://y",
                file_size=1,
                file_type=file_type,
            ),
        ]
    )
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    assert hasattr(
        orch, "_process_firmware_nightlies"
    ), f"DownloadOrchestrator._process_firmware_nightlies missing — {_NOT_IMPL}"
    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()


def test_orch_nightly_all_failure_no_track(tmp_path, cache_manager):
    """All assets fail → no tracking, no cleanup."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)

    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    fd.get_selected_nightly_assets = Mock(return_value=[listing[0]])
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        return_value=DownloadResult(
            success=False,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "x.bin"),
            download_url="http://x",
            file_size=1,
            file_type=file_type,
        )
    )
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    assert hasattr(
        orch, "_process_firmware_nightlies"
    ), f"DownloadOrchestrator._process_firmware_nightlies missing — {_NOT_IMPL}"
    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()


def test_orch_nightly_empty_selected_no_track(tmp_path, cache_manager):
    """Empty selected set → no downloads, no tracking, no cleanup."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)

    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    fd.get_selected_nightly_assets = Mock(return_value=[])
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    assert hasattr(
        orch, "_process_firmware_nightlies"
    ), f"DownloadOrchestrator._process_firmware_nightlies missing — {_NOT_IMPL}"
    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()


def test_orch_nightly_disabled_skips_entirely(tmp_path, cache_manager):
    """CHECK_FIRMWARE_NIGHTLIES=False → fetch never called."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, CHECK_FIRMWARE_NIGHTLIES=False)
    orch = DownloadOrchestrator(config)

    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=[])

    assert hasattr(
        orch, "_process_firmware_nightlies"
    ), f"DownloadOrchestrator._process_firmware_nightlies missing — {_NOT_IMPL}"
    orch._process_firmware_nightlies()
    fd.fetch_firmware_nightlies.assert_not_called()


# ==================================================================
# 10. Cleanup: Keep Count and Latest Preservation
# ==================================================================


def test_cleanup_superseded_nightlies_keep_count(downloader, tmp_path):
    """cleanup_superseded_nightlies removes old builds, keeping the latest N."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    # Create three build directories with files.
    for build in ("2.7.18.aaaaaaa", "2.7.19.bbbbbbb", "2.8.0.f52e2ea"):
        d = base / build
        d.mkdir(parents=True)
        (d / "firmware-rak4631.zip").write_bytes(b"x")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup()
    assert removed == 2
    # Latest build preserved.
    assert (base / "2.8.0.f52e2ea").is_dir()
    assert not (base / "2.7.19.bbbbbbb").is_dir()
    assert not (base / "2.7.18.aaaaaaa").is_dir()


def test_cleanup_superseded_nightlies_keep_two(downloader, tmp_path):
    """Keep count of 2 preserves the two newest builds."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    for build in ("2.7.18.aaaaaaa", "2.7.19.bbbbbbb", "2.8.0.f52e2ea"):
        (base / build).mkdir(parents=True)

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 2
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup()
    assert removed == 1
    assert (base / "2.8.0.f52e2ea").is_dir()
    assert (base / "2.7.19.bbbbbbb").is_dir()
    assert not (base / "2.7.18.aaaaaaa").is_dir()


def test_cleanup_nightly_retention_floor_is_one(downloader, tmp_path):
    """A keep count of zero must be clamped to 1 — never delete the current build."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    (base / "2.8.0.f52e2ea").mkdir(parents=True)

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 0
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup()
    assert removed == 0
    assert (base / "2.8.0.f52e2ea").is_dir()


def test_cleanup_nightly_no_dir(downloader):
    """cleanup_superseded_nightlies returns 0 when the nightlies dir does not exist."""
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    assert cleanup() == 0


def test_cleanup_nightly_preserves_latest_pointer(downloader, tmp_path):
    """cleanup must not remove a valid relative 'latest' pointer inside nightlies/."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    build_dir = base / "2.8.0.f52e2ea"
    build_dir.mkdir(parents=True)
    (build_dir / "firmware.zip").write_bytes(b"x")
    # Create a relative latest symlink (same-directory name) pointing to the build,
    # matching how update_latest_pointer creates managed pointers.
    latest = base / LATEST_POINTER_NAME
    try:
        os.symlink("2.8.0.f52e2ea", str(latest))
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    cleanup()
    # The valid retained latest pointer must survive cleanup.
    assert latest.is_symlink()


def test_cleanup_nightly_rejects_symlinked_root(downloader, tmp_path):
    """A symlinked nightlies root must be rejected (do not follow symlinks)."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    firmware_base = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    firmware_base.mkdir(parents=True)
    real_target = tmp_path / "real_nightlies"
    real_target.mkdir()
    try:
        os.symlink(str(real_target), str(firmware_base / nightly_dir_name))
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    # Must not follow the symlink or delete anything inside real_target.
    assert cleanup() == 0
    assert real_target.is_dir()
    # Nothing inside real_target should have been deleted.
    assert list(real_target.iterdir()) == []


def test_cleanup_nightly_preserves_non_build_dirs(downloader, tmp_path):
    """Non-build-id directories inside nightlies/ must not be deleted."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    (base / "2.8.0.f52e2ea").mkdir(parents=True)
    (base / "not_a_build").mkdir(parents=True)
    (base / "2.8.0.f52e2ea" / "firmware.zip").write_bytes(b"x")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    cleanup()
    assert (base / "not_a_build").is_dir()


def test_cleanup_nightly_same_base_current_survives(downloader, tmp_path):
    """current_build_id occupies one slot under the exact-max retention limit.

    Three builds share base 2.8.0 but differ in hash suffix:
      - 2.8.0.aaaaaaa  (the just-downloaded current build)
      - 2.8.0.bbbbbbb  (an older build)
      - 2.8.0.f52e2ea  (the oldest build)

    With keep_limit=1 and current_build_id=2.8.0.aaaaaaa, the current build
    consumes the only slot: both other builds are removed (exact maximum
    including current). The deterministic mtime+name tiebreak — never hash
    chronology — decides which other builds are removed when current is pinned.
    """
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    current = "2.8.0.aaaaaaa"
    middle = "2.8.0.bbbbbbb"
    oldest = "2.8.0.f52e2ea"
    for build in (current, middle, oldest):
        d = base / build
        d.mkdir(parents=True)
        (d / "firmware.zip").write_bytes(b"x")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup(current_build_id=current)

    # Current build must survive; it occupies the single retention slot.
    assert (base / current).is_dir()
    # Both non-current builds are removed under the exact-max rule.
    assert not (base / middle).is_dir()
    assert not (base / oldest).is_dir()
    assert removed == 2


def test_cleanup_nightly_same_base_current_survives_without_arg(downloader, tmp_path):
    """Without current_build_id, mtime+name tiebreak alone decides what lives.

    With no current pin and keep_limit=1, the deterministic ordering
    (mtime descending, name descending tiebreak) retains exactly one build.
    """
    nightly_dir = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir
    first = "2.8.0.aaaaaaa"
    middle = "2.8.0.bbbbbbb"
    last = "2.8.0.f52e2ea"
    for build in (first, middle, last):
        (base / build).mkdir(parents=True)
        (base / build / "firmware.zip").write_bytes(b"x")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup()

    # Exactly one build survives (exact maximum, no current pin).
    assert removed == 2
    survivors = [p.name for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
    assert len(survivors) == 1


# ==================================================================
# 11. Stable Cleanup Preserves Nightlies
# ==================================================================


def test_stable_cleanup_preserves_nightlies_dir(downloader, tmp_path):
    """cleanup_old_versions (stable) must not remove firmware/nightlies/."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    firmware_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    nightly_dir = firmware_dir / nightly_dir_name
    nightly_build = nightly_dir / BUILD_2_8_0
    nightly_build.mkdir(parents=True)
    (nightly_build / "firmware.zip").write_bytes(b"x")

    # Also create a stable release dir so cleanup has something to scan.
    stable_dir = firmware_dir / "v2.7.20"
    stable_dir.mkdir(parents=True)
    (stable_dir / "firmware.zip").write_bytes(b"x")

    # Run stable cleanup with keep_limit=0 and no cached releases.
    downloader.config["FILTER_REVOKED_RELEASES"] = False
    downloader.cleanup_old_versions(
        keep_limit=0, cached_releases=[Release(tag_name="v2.8.0", prerelease=False)]
    )

    # The nightlies directory and its contents must survive.
    assert nightly_dir.is_dir()
    assert nightly_build.is_dir()
    assert (nightly_build / "firmware.zip").exists()


def test_stable_cleanup_preserves_nightlies_with_symlink(downloader, tmp_path):
    """Stable cleanup must not follow or remove a nightlies symlink."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    firmware_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    firmware_dir.mkdir(parents=True)
    real_nightlies = tmp_path / "real_nightlies"
    real_nightlies.mkdir()
    (real_nightlies / BUILD_2_8_0).mkdir()
    try:
        os.symlink(str(real_nightlies), str(firmware_dir / nightly_dir_name))
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    downloader.config["FILTER_REVOKED_RELEASES"] = False
    downloader.cleanup_old_versions(
        keep_limit=0, cached_releases=[Release(tag_name="v2.8.0", prerelease=False)]
    )

    # Symlink must survive.
    assert (firmware_dir / nightly_dir_name).is_symlink()
    # Real target contents must survive.
    assert (real_nightlies / BUILD_2_8_0).is_dir()


# ==================================================================
# 12. Generic Prerelease Scan Excludes firmware-nightly
# ==================================================================


def test_scan_prerelease_directories_excludes_firmware_nightly():
    """scan_prerelease_directories must not return 'nightly' for any stable floor.

    The history API admits prerelease bases strictly newer than the supplied
    stable release, so callers pass the *preceding* stable (e.g. ``2.7.19`` when
    a ``2.7.20.<sha>`` prerelease should be admitted).  ``firmware-nightly`` must
    never appear in the result regardless.
    """
    manager = PrereleaseHistoryManager()
    dirs = [
        "firmware-nightly",
        "firmware-2.7.20.abcdef0",
        "firmware-2.8.0.f52e2ea",
        "firmware-2.7.19.1234567",
    ]
    result = manager.scan_prerelease_directories(dirs, "2.7.19")
    # "nightly" must never appear in the results.
    assert "nightly" not in result
    # 2.7.20 and 2.8.0 prerelease identifiers are admitted (> 2.7.19);
    # 2.7.19.* is rejected (not strictly newer than the stable floor).
    assert "2.7.20.abcdef0" in result
    assert "2.8.0.f52e2ea" in result
    assert "2.7.19.1234567" not in result


def test_scan_prerelease_directories_excludes_firmware_nightly_for_2_8():
    """The exclusion holds for any stable floor; 2.8.0 admits against 2.7.26."""
    manager = PrereleaseHistoryManager()
    dirs = [
        "firmware-nightly",
        f"firmware-{BUILD_2_8_0}",
    ]
    result = manager.scan_prerelease_directories(dirs, "2.7.26")
    assert "nightly" not in result
    assert BUILD_2_8_0 in result


def test_firmware_nightly_not_treated_as_prerelease_dir(downloader, mock_cache_manager):
    """download_repo_prerelease_firmware must not treat firmware-nightly as a prerelease."""
    # When scanning repo dirs, firmware-nightly must not be selected as an active dir.
    mock_cache_manager.get_repo_directories = Mock(
        return_value=["firmware-nightly", "firmware-2.7.20.abcdef0"]
    )
    mock_cache_manager.get_repo_contents = Mock(return_value=[])
    downloader.cache_manager = mock_cache_manager

    with (
        patch(
            "fetchtastic.download.firmware.PrereleaseHistoryManager"
            ".get_latest_active_prerelease_from_history",
            return_value=(None, []),
        ),
    ):
        successes, failures, active_dir, _ = (
            downloader.download_repo_prerelease_firmware("v2.7.20")
        )
    # active_dir must not be "firmware-nightly".
    assert active_dir != "firmware-nightly"


# ==================================================================
# 13. Production 2.8 Nightly Fixture
# ==================================================================


def test_production_2_8_nightly_fixture_listing_shape():
    """The production 2.8 nightly fixture models the live flat directory shape."""
    listing = _make_nightly_listing()
    assert len(listing) >= 15  # representative subset of ~487 live files

    # Every entry has the GitHub Contents API fields.
    for entry in listing:
        assert "name" in entry
        assert "path" in entry
        assert "download_url" in entry
        assert "size" in entry
        assert entry["type"] == "file"

    # The release manifest is present and correctly named.
    names = [e["name"] for e in listing]
    assert MANIFEST_2_8_0 in names

    # Download URLs point to the firmware-nightly raw path.
    manifest_entry = next(e for e in listing if e["name"] == MANIFEST_2_8_0)
    assert "firmware-nightly" in manifest_entry["download_url"]
    assert manifest_entry["path"] == f"firmware-nightly/{MANIFEST_2_8_0}"


def test_production_2_8_nightly_build_id_round_trip(downloader):
    """The production 2.8 fixture build-id parses correctly end-to-end."""
    listing = _make_nightly_listing()
    get_build = _require_method(downloader, "get_nightly_build_id")
    build_id = get_build(listing)
    assert build_id == BUILD_2_8_0

    parse = _require_method(downloader, "parse_nightly_build_id")
    assert parse(MANIFEST_2_8_0) == BUILD_2_8_0


def test_production_2_8_nightly_device_manifests_rejected(downloader):
    """All per-device manifests in the 2.8 fixture must be rejected by build-id parsing."""
    listing = _make_nightly_listing()
    parse = _require_method(downloader, "parse_nightly_build_id")
    device_manifests = [e["name"] for e in listing if e["name"].endswith(".mt.json")]
    assert len(device_manifests) >= 3
    for name in device_manifests:
        assert parse(name) is None, f"Device manifest {name} must not yield a build-id"


def test_production_2_8_nightly_selected_assets(downloader):
    """The 2.8 fixture with EXTRACT_PATTERNS=['rak4631-'] selects the right files."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    # Must include the rak4631 .uf2, .mt.json, -ota.zip and the release manifest.
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert any("rak4631" in n and n.endswith(".mt.json") for n in names)
    assert any("rak4631" in n and n.endswith("-ota.zip") for n in names)
    assert MANIFEST_2_8_0 in names
    # Must NOT include other devices.
    assert not any("tbeam" in n for n in names)
    assert not any("heltec" in n for n in names)
    # Must NOT include HEX (excluded) or underscore variants (excluded).
    assert not any(n.endswith(".hex") for n in names)
    assert not any("rak4631_" in n for n in names)


def test_production_2_8_nightly_storage_path(downloader, tmp_path):
    """The 2.8 fixture stores files under firmware/nightlies/2.8.0.f52e2ea/."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    get_path = _require_method(downloader, "get_nightly_target_path")
    target = get_path(BUILD_2_8_0, "firmware-rak4631-2.8.0.f52e2ea.zip", create=True)
    expected = str(
        tmp_path
        / "downloads"
        / FIRMWARE_DIR_NAME
        / nightly_dir_name
        / BUILD_2_8_0
        / "firmware-rak4631-2.8.0.f52e2ea.zip"
    )
    assert target == expected
    assert os.path.isdir(os.path.dirname(target))


# ==================================================================
# 14. PC Final Correctness Pass — Regression Coverage
# Each test locks one of the five P1 blockers or a review-comment fix.
# ==================================================================


import io  # noqa: E402  (local import keeps the header block above clean)
import re  # noqa: E402
import zipfile  # noqa: E402

from fetchtastic.utils import save_file_hash  # noqa: E402


def _write_valid_nightly_asset(downloader, build_id, entry):
    """Write a real, valid nightly asset on disk so the validator accepts it.

    Creates a real ZIP for ``*.zip`` entries, valid JSON for the release
    manifest, a valid per-device manifest (``*.mt.json``) with the required
    ``version``/``platformioTarget``/``files`` fields, and raw bytes otherwise.
    The entry's ``size`` is normalized to the actual on-disk byte count so the
    validator's exact-size check passes, and the correct SHA-256 is persisted
    so ``verify_file_integrity`` passes.
    """
    from fetchtastic.utils import calculate_sha256

    name = entry["name"]
    target = downloader.get_nightly_target_path(build_id, name, create=True)
    lower = name.lower()
    if lower.endswith(".zip"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("payload.bin", b"x" * max(1, int(entry.get("size", 1))))
        data = buf.getvalue()
    elif downloader.parse_nightly_build_id(name) is not None:
        data = json.dumps({"build_id": build_id, "notes": "x" * 32}).encode("utf-8")
    elif lower.endswith(".mt.json"):
        # Per-device manifest: version == build_id, nonempty platformioTarget,
        # files list of records with nonempty string name.
        token_match = re.search(r"(\d+\.\d+\.\d+\.[a-f0-9]{6,})", name, re.IGNORECASE)
        version = token_match.group(1).lower() if token_match else build_id
        device_target = name.removeprefix("firmware-").split("-")[0]
        if "_" in name.split(f"-{version}")[0]:
            device_target = device_target.split("_")[0]
        manifest = {
            "version": version,
            "platformioTarget": device_target,
            "files": [
                {
                    "name": f"firmware-{device_target}-{version}.uf2",
                    "md5": "d41d8cd98f00b204e9800998ecf8427e",
                    "bytes": 1024,
                },
            ],
        }
        data = json.dumps(manifest).encode("utf-8")
    else:
        size = int(entry.get("size", 1))
        data = (b"x" * size)[:size] if size > 0 else b""
    Path(target).write_bytes(data)
    entry["size"] = len(data)  # exact-match the validator's size check
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    return target


# --- B1: Tracking failure must stop finalization -------------------


def test_orch_nightly_tracking_failure_no_cleanup_no_pointer(tmp_path, cache_manager):
    """Tracking failure → no cleanup, no pointer, no run-scoped id (B1)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)

    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    selected = [listing[0], listing[4]]
    fd.get_selected_nightly_assets = Mock(return_value=selected)
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        return_value=DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "ok.bin"),
            download_url="http://x",
            file_size=1,
            file_type=file_type,
        )
    )
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "ok.bin"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=False)  # tracking FAILS
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_called_once_with(BUILD_2_8_0)
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()
    assert orch.latest_firmware_nightly_build_id is None


# --- B2: File validation — wrong size, bad zip, bad manifest -------


def test_download_nightly_asset_wrong_size_fails_non_retryable(
    downloader, mock_cache_manager
):
    """A downloaded file whose size does not match must fail non-retryably (B2)."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=999_999)
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    # download_file_with_retry writes a valid zip but wrong size.
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("p", b"x")
    Path(target).write_bytes(payload.getvalue())

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry", return_value=True
    ):
        # Force the download path by removing any pre-existing file first.
        if os.path.exists(target):
            os.remove(target)
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is False
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    assert result.error_type == ERROR_TYPE_VALIDATION
    # Bad file + hash sidecar must have been removed.
    assert not os.path.exists(target)


def test_validate_nightly_asset_rejects_corrupt_zip(downloader):
    """A corrupt ZIP must fail validation and be removed (B2)."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=10)
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    Path(target).write_bytes(b"not a zip" + b"\0" * 1)  # 10 bytes, not a zip

    ok, reason = downloader._validate_nightly_asset(target, entry["name"], 10)
    assert ok is False
    assert "ZIP" in reason or "integrity" in reason.lower()


def test_validate_nightly_asset_rejects_bad_manifest_json(downloader):
    """An invalid release manifest JSON must fail validation (B2)."""
    manifest_name = f"firmware-{BUILD_2_8_0}.json"
    bad = b"not json!"  # 9 bytes; size matches so we reach the JSON check.
    target = downloader.get_nightly_target_path(BUILD_2_8_0, manifest_name, create=True)
    Path(target).write_bytes(bad)

    ok, reason = downloader._validate_nightly_asset(target, manifest_name, len(bad))
    assert ok is False
    assert "manifest" in reason.lower() or "json" in reason.lower()


def test_validate_nightly_asset_rejects_symlink_target(downloader):
    """A symlink target must be rejected outright (B2/B5)."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=5)
    real = downloader.get_nightly_target_path(BUILD_2_8_0, "real.zip", create=True)
    Path(real).write_bytes(b"real")
    link = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(real, link)
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    ok, reason = downloader._validate_nightly_asset(link, entry["name"], 5)
    assert ok is False
    assert "symlink" in reason.lower() or "regular" in reason.lower()


# --- MD5 verification (meshtastic/firmware#11719 publishes md5 per file) ---


def test_validate_nightly_asset_accepts_matching_md5(downloader):
    """A file whose MD5 matches the expected value must validate cleanly."""
    payload = b"hello nightly"
    expected = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    Path(target).write_bytes(payload)

    ok, reason = downloader._validate_nightly_asset(
        target, entry["name"], len(payload), expected_md5=expected
    )
    assert ok is True
    assert reason == ""


def test_validate_nightly_asset_rejects_mismatched_md5(downloader):
    """A file whose MD5 doesn't match the expected value must fail validation."""
    payload = b"hello nightly"
    wrong = "f" * 32
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    Path(target).write_bytes(payload)

    ok, reason = downloader._validate_nightly_asset(
        target, entry["name"], len(payload), expected_md5=wrong
    )
    assert ok is False
    assert "MD5" in reason


def test_validate_nightly_asset_md5_check_is_case_insensitive(downloader):
    """MD5 comparison must be case-insensitive (manifests sometimes uppercase)."""
    payload = b"hello nightly"
    expected = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    Path(target).write_bytes(payload)

    ok, reason = downloader._validate_nightly_asset(
        target, entry["name"], len(payload), expected_md5=expected.upper()
    )
    assert ok is True
    assert reason == ""


def test_validate_nightly_asset_no_md5_check_when_not_provided(downloader):
    """When expected_md5 is None/empty, no MD5 check runs (legacy path preserved)."""
    payload = b"hello nightly"
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    Path(target).write_bytes(payload)

    ok, reason = downloader._validate_nightly_asset(
        target, entry["name"], len(payload), expected_md5=None
    )
    assert ok is True


def test_download_nightly_asset_md5_mismatch_fails_non_retryable(
    downloader, mock_cache_manager
):
    """A downloaded file whose MD5 doesn't match expected_md5 must fail non-retryably."""
    payload = b"corrupted-bytes"
    wrong_md5 = "0" * 32
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    entry["expected_md5"] = wrong_md5
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    if os.path.exists(target):
        os.remove(target)

    def _fake_download(url, path):
        Path(path).write_bytes(payload)
        return True

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=_fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    assert result.success is False
    assert result.is_retryable is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    assert "MD5" in (result.error_message or "")
    # Bad file must have been removed.
    assert not os.path.exists(target)


def test_download_nightly_asset_md5_match_succeeds(downloader, mock_cache_manager):
    """A downloaded file whose MD5 matches expected_md5 must succeed."""
    payload = b"good-bytes"
    expected = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    entry = _contents_entry("firmware-tbeam-2.8.0.f52e2ea.bin", size=len(payload))
    entry["expected_md5"] = expected
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    if os.path.exists(target):
        os.remove(target)

    def _fake_download(url, path):
        Path(path).write_bytes(payload)
        return True

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=_fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert os.path.exists(target)


def _nightly_target_entry(
    name: str,
    *,
    size: int,
    expected_md5: str,
    target_id: str = f"tbeam-{BUILD_2_8_0}",
) -> dict:
    """Build a nightly file entry recorded from a per-target manifest."""
    entry = _contents_entry(name, size=size)
    entry["download_url"] = f"{NIGHTLY_BASE}/{name}"
    entry["expected_md5"] = expected_md5
    entry["nightly_target_id"] = target_id
    return entry


def _fresh_target_manifest(name: str, payload: bytes) -> dict:
    """Build a fresh per-target manifest body describing one published file."""
    return {
        "version": BUILD_2_8_0,
        "platformioTarget": "tbeam",
        "files": [
            {
                "name": name,
                "md5": hashlib.md5(payload, usedforsecurity=False).hexdigest(),
                "bytes": len(payload),
            }
        ],
    }


def _write_payloads(pattern: list[bytes]):
    """Return a fake download side effect writing queued payloads in order."""
    urls: list[str] = []
    payloads = iter(pattern)

    def _fake_download(url: str, path: str) -> bool:
        urls.append(url)
        Path(path).write_bytes(next(payloads))
        return True

    return urls, _fake_download


def test_download_nightly_asset_md5_mismatch_recovers_with_cache_busted_retry(
    downloader, mock_cache_manager
):
    """A stale manifest/asset pair retries once through cache-busted URLs."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    stale_payload = b"stale-bytes"
    fresh_payload = b"fresh-bytes"
    entry = _nightly_target_entry(name, size=len(stale_payload), expected_md5="0" * 32)
    fresh_md5 = hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([stale_payload, fresh_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert result.is_retryable is False
    assert len(urls) == 2
    assert urls[0] == f"{NIGHTLY_BASE}/{name}"
    assert urls[1].startswith(f"{NIGHTLY_BASE}/{name}?")
    assert "fetchtastic_cachebust=" in urls[1]
    mock_cache_manager.get_nightly_target_manifest.assert_called_once_with(
        f"tbeam-{BUILD_2_8_0}", force_refresh=True, cache_bust=True
    )
    assert entry["expected_md5"] == fresh_md5
    assert entry["size"] == len(fresh_payload)
    assert result.file_size == len(fresh_payload)
    assert Path(target).read_bytes() == fresh_payload


def test_download_nightly_asset_stale_binary_recovers_with_same_manifest_md5(
    downloader, mock_cache_manager
):
    """A stale binary retries even when the manifest MD5 is unchanged."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    stale_payload = b"stale-bytes"
    fresh_payload = b"fresh-bytes"
    fresh_md5 = hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    entry = _nightly_target_entry(name, size=len(fresh_payload), expected_md5=fresh_md5)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([stale_payload, fresh_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert len(urls) == 2
    assert entry["expected_md5"] == fresh_md5
    assert Path(target).read_bytes() == fresh_payload


def test_download_nightly_asset_stale_manifest_recovers_without_redownloading_asset(
    downloader, mock_cache_manager
):
    """A manifest-only stale copy accepts matching downloaded bytes as-is."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    fresh_payload = b"fresh-bytes"
    fresh_md5 = hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    entry = _nightly_target_entry(name, size=len(fresh_payload), expected_md5="0" * 32)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([fresh_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert len(urls) == 1
    assert entry["expected_md5"] == fresh_md5
    assert Path(target).read_bytes() == fresh_payload


def test_download_nightly_asset_size_mismatch_recovers_with_cache_busted_retry(
    downloader, mock_cache_manager
):
    """A size mismatch triggers the same cache-busted manifest and asset retry."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    short_payload = b"short"
    fresh_payload = b"fresh-bytes"
    entry = _nightly_target_entry(
        name,
        size=len(fresh_payload),
        expected_md5=hashlib.md5(short_payload, usedforsecurity=False).hexdigest(),
    )
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([short_payload, fresh_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert len(urls) == 2
    assert (
        entry["expected_md5"]
        == hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    )
    assert entry["size"] == len(fresh_payload)


def test_download_nightly_asset_cache_busted_retry_mismatch_fails_non_retryable(
    downloader, mock_cache_manager
):
    """A cache-busted retry that still mismatches fails as a validation error."""
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    bad_payload = b"still-bad"
    fresh_payload = b"fresh-bytes"
    entry = _nightly_target_entry(name, size=len(bad_payload), expected_md5="0" * 32)
    fresh_md5 = hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([bad_payload, bad_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    assert "MD5 mismatch" in (result.error_message or "")
    assert fresh_md5 in (result.error_message or "")
    assert entry["expected_md5"] == "0" * 32
    assert not os.path.exists(target)
    assert len(urls) == 2


@pytest.mark.parametrize(
    "manifest_kind", ["empty", "wrong-version", "missing-file", "missing-md5"]
)
def test_download_nightly_asset_unusable_cache_busted_manifest_fails_as_today(
    downloader, mock_cache_manager, manifest_kind
):
    """A missing or malformed refreshed manifest falls back to today's failure."""
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    bad_payload = b"bad-bytes"
    entry = _nightly_target_entry(name, size=len(bad_payload), expected_md5="0" * 32)
    manifests = {
        "empty": {},
        "wrong-version": {
            "version": "9.9.9.abcdef0",
            "files": [{"name": name, "md5": "a" * 32, "bytes": len(bad_payload)}],
        },
        "missing-file": {
            "version": BUILD_2_8_0,
            "files": [
                {"name": "other.bin", "md5": "a" * 32, "bytes": len(bad_payload)}
            ],
        },
        "missing-md5": {
            "version": BUILD_2_8_0,
            "files": [{"name": name, "md5": "", "bytes": len(bad_payload)}],
        },
    }
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=manifests[manifest_kind]
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([bad_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    assert "0" * 32 in (result.error_message or "")
    assert entry["expected_md5"] == "0" * 32
    assert not os.path.exists(target)
    assert len(urls) == 1
    mock_cache_manager.get_nightly_target_manifest.assert_called_once_with(
        f"tbeam-{BUILD_2_8_0}", force_refresh=True, cache_bust=True
    )


def test_download_nightly_asset_manifest_refresh_error_fails_as_today(
    downloader, mock_cache_manager
):
    """A transport error refreshing the manifest falls back to today's failure."""
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    bad_payload = b"bad-bytes"
    entry = _nightly_target_entry(name, size=len(bad_payload), expected_md5="0" * 32)
    mock_cache_manager.get_nightly_target_manifest = Mock(
        side_effect=requests.ConnectionError("cdn down")
    )
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([bad_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    assert "0" * 32 in (result.error_message or "")
    assert not os.path.exists(target)
    assert len(urls) == 1
    mock_cache_manager.get_nightly_target_manifest.assert_called_once_with(
        f"tbeam-{BUILD_2_8_0}", force_refresh=True, cache_bust=True
    )


def test_download_nightly_asset_zip_integrity_failure_skips_cache_bust_retry(
    downloader, mock_cache_manager
):
    """Non-hash validation failures do not fetch a fresh manifest or retry."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.zip"
    bad_payload = b"not-a-zip!"
    entry = _nightly_target_entry(
        name,
        size=len(bad_payload),
        expected_md5=hashlib.md5(bad_payload, usedforsecurity=False).hexdigest(),
    )
    mock_cache_manager.get_nightly_target_manifest = Mock(return_value={})
    downloader.cache_manager = mock_cache_manager
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    urls, fake_download = _write_payloads([bad_payload])

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert "ZIP" in (result.error_message or "")
    mock_cache_manager.get_nightly_target_manifest.assert_not_called()
    assert len(urls) == 1


def test_download_nightly_asset_network_failure_preserves_target_id_for_retry(
    downloader,
):
    """A network failure carries the target id needed for cache-skew recovery."""
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    entry = _nightly_target_entry(name, size=4, expected_md5="a" * 32)
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=requests.RequestException("boom"),
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is True
    assert result.error_details == {
        "expected_md5": "a" * 32,
        "nightly_target_id": f"tbeam-{BUILD_2_8_0}",
    }


def test_download_nightly_asset_executable_only_after_validation(
    downloader, mock_cache_manager
):
    """The executable bit must be set only after successful validation (B2)."""
    from fetchtastic.utils import calculate_sha256

    entry = _contents_entry("device-install.sh", size=4)
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)

    def _fake_download(url, path):
        Path(path).write_bytes(b"abcd")
        save_file_hash(path, calculate_sha256(path) or "0" * 64)
        return True

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=_fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert os.path.exists(target)
    import stat as _stat

    mode = _stat.S_IMODE(os.stat(target).st_mode)
    assert mode & 0o111, "executable bit should be set for *.sh after validation"


# --- B3: Retry dispatch + reconciliation ---------------------------


def test_retry_single_failure_dispatches_firmware_nightly(tmp_path):
    """_retry_single_failure must dispatch FILE_TYPE_FIRMWARE_NIGHTLY (B3)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    # Canonical managed path so the retry revalidation accepts the target.
    target = fd.get_nightly_target_path(BUILD_2_8_0, "night.bin", create=True)
    # Pre-place a valid file so download + validation succeed.
    Path(target).write_bytes(b"payload")
    save_file_hash(target, "2" * 64)
    fd._validate_nightly_asset = Mock(return_value=(True, ""))

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=7,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    with (
        patch.object(fd, "download", return_value=True) as mock_download,
        patch.object(fd, "verify", return_value=True),
    ):
        result = orch._retry_single_failure(failed)

    assert result.success is True
    mock_download.assert_called_once()


def test_retry_single_failure_nightly_bad_size_non_retryable(tmp_path):
    """A retried nightly asset that fails validation must be non-retryable (B3)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    # Canonical managed path so the retry revalidation accepts the target.
    target = fd.get_nightly_target_path(BUILD_2_8_0, "night.bin", create=True)
    Path(target).write_bytes(b"short")
    save_file_hash(target, "3" * 64)
    # Validation reports a size mismatch.
    fd._validate_nightly_asset = Mock(
        return_value=(False, "size mismatch: expected 100, got 5")
    )

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=100,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    with (
        patch.object(fd, "download", return_value=True),
        patch.object(fd, "verify", return_value=True),
    ):
        result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False


def test_retry_single_failure_nightly_md5_mismatch_recovers_with_cache_busted_retry(
    tmp_path, mock_cache_manager
):
    """A retry that hits stale CDN bytes recovers through cache-busted URLs."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.cache_manager = mock_cache_manager
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    bad_payload = b"stale-bytes"
    fresh_payload = b"fresh-bytes"
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url=f"{NIGHTLY_BASE}/{name}",
        file_size=len(bad_payload),
        file_type=file_type,
        is_retryable=True,
        error_details={
            "expected_md5": "0" * 32,
            "nightly_target_id": f"tbeam-{BUILD_2_8_0}",
        },
    )
    cache_bust_urls, cache_bust_download = _write_payloads([fresh_payload])

    def _fake_retry_download(url: str, path: str) -> bool:
        Path(path).write_bytes(bad_payload)
        return True

    with (
        patch.object(fd, "download", side_effect=_fake_retry_download),
        patch.object(fd, "verify", return_value=True),
        patch(
            "fetchtastic.download.firmware.download_file_with_retry",
            side_effect=cache_bust_download,
        ),
    ):
        result = orch._retry_single_failure(failed)

    assert result.success is True
    assert result.error_message is None
    assert result.is_retryable is False
    assert result.file_size == len(fresh_payload)
    assert result.retry_count == failed.retry_count
    assert len(cache_bust_urls) == 1
    assert cache_bust_urls[0].startswith(f"{NIGHTLY_BASE}/{name}?")
    assert "fetchtastic_cachebust=" in cache_bust_urls[0]
    mock_cache_manager.get_nightly_target_manifest.assert_called_once_with(
        f"tbeam-{BUILD_2_8_0}", force_refresh=True, cache_bust=True
    )


def test_retry_failed_downloads_recovers_pending_entry_through_finalization(
    tmp_path, mock_cache_manager
):
    """Recovery through aggregation must refresh the pending entry's metadata
    so the post-retry reconciliation can finalize the nightly transaction."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.cache_manager = mock_cache_manager
    name = f"firmware-tbeam-{BUILD_2_8_0}.bin"
    bad_payload = b"stale-bytes"
    fresh_payload = b"fresh-payload-bytes"
    mock_cache_manager.get_nightly_target_manifest = Mock(
        return_value=_fresh_target_manifest(name, fresh_payload)
    )
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(target):
        os.remove(target)
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    stale_md5 = "0" * 32
    pending_entry = {
        "name": name,
        "download_url": f"{NIGHTLY_BASE}/{name}",
        "size": len(bad_payload),
        "expected_md5": stale_md5,
        "nightly_target_id": f"tbeam-{BUILD_2_8_0}",
    }
    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url=pending_entry["download_url"],
        file_size=len(bad_payload),
        file_type=file_type,
        is_retryable=True,
        error_details={
            "expected_md5": stale_md5,
            "nightly_target_id": f"tbeam-{BUILD_2_8_0}",
        },
    )
    orch.failed_downloads = [failed]
    orch.download_results = []
    orch._pending_nightly_build_id = BUILD_2_8_0
    orch._pending_nightly_entries = [pending_entry]
    cache_bust_urls, cache_bust_download = _write_payloads([fresh_payload])

    def _fake_retry_download(url: str, path: str) -> bool:
        Path(path).write_bytes(bad_payload)
        return True

    with (
        patch.object(fd, "download", side_effect=_fake_retry_download),
        patch.object(fd, "verify", return_value=True),
        patch(
            "fetchtastic.download.firmware.download_file_with_retry",
            side_effect=cache_bust_download,
        ),
        patch.object(fd, "update_nightly_tracking", return_value=True),
        patch.object(fd, "cleanup_superseded_nightlies", return_value=0),
        patch.object(fd, "update_latest_pointer_for_nightly", return_value=True),
    ):
        orch._retry_failed_downloads()
        orch._finalize_nightly_transaction_if_complete()

    # The retry recovered through the cache-busted URL and aggregated the
    # refreshed size into download_results.
    assert len(cache_bust_urls) == 1
    assert len(orch.download_results) == 1
    aggregated = orch.download_results[0]
    assert aggregated.success is True
    assert aggregated.file_size == len(fresh_payload)
    # The pending entry was refreshed in place with the recovered metadata.
    assert pending_entry["expected_md5"] == (
        hashlib.md5(fresh_payload, usedforsecurity=False).hexdigest()
    )
    assert pending_entry["size"] == len(fresh_payload)
    # The transaction finalized: pending state cleared.
    assert orch._pending_nightly_build_id is None
    assert orch._pending_nightly_entries == []
    assert orch.nightly_run_state.value in {
        "finalized_with_download",
        "maintenance_only",
    }


def test_retry_failed_downloads_propagates_recovered_file_size(tmp_path):
    """A successful retry's refreshed size must replace the stale size in the
    aggregated download_results entry."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path)
    orch = DownloadOrchestrator(config)
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(tmp_path / "asset.bin"),
        download_url="http://x/asset.bin",
        file_size=4,
        file_type=file_type,
        is_retryable=True,
    )
    orch.failed_downloads = [failed]
    orch.download_results = []
    recovered = DownloadResult(
        success=True,
        release_tag=BUILD_2_8_0,
        file_path=Path(tmp_path / "asset.bin"),
        download_url="http://x/asset.bin",
        file_size=11,
        file_type=file_type,
    )
    with patch.object(orch, "_retry_single_failure", return_value=recovered):
        orch._retry_failed_downloads()

    assert len(orch.download_results) == 1
    assert orch.download_results[0].file_size == 11


def test_finalize_nightly_transaction_partial_retry_finalizes_nothing(tmp_path):
    """Post-retry reconciliation must not finalize when an asset is still failing (B3)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    listing = _make_nightly_listing()
    asset1, asset2 = listing[0], listing[4]
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    # Only asset1 succeeded; asset2 still failing after retries.
    orch.download_results = [
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "a"),
            download_url=asset1["download_url"],
            file_size=1,
            file_type=file_type,
        )
    ]
    orch._pending_nightly_build_id = BUILD_2_8_0
    orch._pending_nightly_entries = [asset1, asset2]
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._finalize_nightly_transaction_if_complete()

    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()
    assert orch.latest_firmware_nightly_build_id is None


def test_finalize_nightly_transaction_all_success_finalizes_once(tmp_path):
    """Post-retry reconciliation finalizes exactly once when all succeed (B3)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    listing = _make_nightly_listing()
    asset1, asset2 = listing[0], listing[4]
    asset2["expected_md5"] = "b" * 32
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    orch.download_results = [
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "a"),
            download_url=asset1["download_url"],
            file_size=1,
            file_type=file_type,
        ),
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "b"),
            download_url=asset2["download_url"],
            file_size=1,
            file_type=file_type,
        ),
    ]
    orch._pending_nightly_build_id = BUILD_2_8_0
    orch._pending_nightly_entries = [asset1, asset2]
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._finalize_nightly_transaction_if_complete()

    fd._validate_nightly_asset.assert_any_call(
        str(tmp_path / "x"),
        asset2["name"],
        asset2.get("size"),
        expected_md5=asset2["expected_md5"],
    )
    fd.update_nightly_tracking.assert_called_once_with(BUILD_2_8_0)
    fd.cleanup_superseded_nightlies.assert_called_once_with(BUILD_2_8_0)
    fd.update_latest_pointer_for_nightly.assert_called_once_with(BUILD_2_8_0)
    assert orch.latest_firmware_nightly_build_id == BUILD_2_8_0


def test_finalize_nightly_transaction_tracking_failure_finalizes_nothing(tmp_path):
    """Tracking failure during reconciliation must not finalize (B1 + B3)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    listing = _make_nightly_listing()
    asset1 = listing[0]
    file_type = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    orch.download_results = [
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "a"),
            download_url=asset1["download_url"],
            file_size=1,
            file_type=file_type,
        )
    ]
    orch._pending_nightly_build_id = BUILD_2_8_0
    orch._pending_nightly_entries = [asset1]
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=False)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._finalize_nightly_transaction_if_complete()

    fd.update_nightly_tracking.assert_called_once_with(BUILD_2_8_0)
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()
    assert orch.latest_firmware_nightly_build_id is None


# --- B4: Retention exact maximum including current -----------------


def test_cleanup_nightly_current_occupies_one_slot(downloader, tmp_path):
    """keep_limit=2 with current → current + exactly one other survive (B4)."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    current = "2.8.0.aaaaaaa"
    other_a = "2.8.0.bbbbbbb"
    other_b = "2.8.0.ccccccc"
    for build in (current, other_a, other_b):
        d = base / build
        d.mkdir(parents=True)
        (d / "firmware.zip").write_bytes(b"x")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 2
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    removed = cleanup(current_build_id=current)

    # Exactly two survive: current + one other. The third is removed.
    assert removed == 1
    assert (base / current).is_dir()
    survivors = [p.name for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
    assert len(survivors) == 2
    assert current in survivors


def test_cleanup_nightly_uses_safe_rmtree_not_raw(tmp_path, monkeypatch):
    """Nightly cleanup must route removals through _safe_rmtree (B4/B5).

    _safe_rmtree internally calls shutil.rmtree, so we cannot block raw
    rmtree globally; instead we spy on _safe_rmtree and confirm it is the
    only removal path used by the nightly cleanup.
    """
    import fetchtastic.download.firmware as firmware_mod

    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    for build in ("2.7.18.aaaaaaa", "2.8.0.f52e2ea"):
        d = base / build
        d.mkdir(parents=True)
        (d / "firmware.zip").write_bytes(b"x")

    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP": 1,
    }
    from fetchtastic.download.cache import CacheManager
    from fetchtastic.download.files import _safe_rmtree as real_safe_rmtree

    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))

    safe_calls: list[str] = []

    def _spy_safe_rmtree(path, base_dir, name):
        safe_calls.append(name)
        return real_safe_rmtree(path, base_dir, name)

    monkeypatch.setattr(firmware_mod, "_safe_rmtree", _spy_safe_rmtree)

    removed = dl.cleanup_superseded_nightlies(current_build_id="2.8.0.f52e2ea")
    assert removed == 1
    assert len(safe_calls) == 1


# --- B5: Path safety — build-id, symlinks, traversal ---------------


def test_resolve_nightly_dir_rejects_bad_build_id(downloader):
    """A build-id that fails the strict regex must be rejected (B5)."""
    resolve = _require_method(downloader, "_resolve_nightly_dir")
    with pytest.raises(ValueError):
        resolve("../../../etc/passwd")
    with pytest.raises(ValueError):
        resolve("not-a-build-id")


def test_resolve_nightly_dir_rejects_symlinked_root(downloader, tmp_path):
    """A symlinked nightly root must be rejected (B5)."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    firmware_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    firmware_dir.mkdir(parents=True)
    real_target = tmp_path / "real_nightlies"
    real_target.mkdir()
    try:
        os.symlink(str(real_target), str(firmware_dir / nightly_dir_name))
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    resolve = _require_method(downloader, "_resolve_nightly_dir")
    with pytest.raises(ValueError):
        resolve(BUILD_2_8_0)
    # The symlinked root must not be followed.
    assert (firmware_dir / nightly_dir_name).is_symlink()


def test_download_nightly_asset_rejects_symlink_target(downloader):
    """A pre-existing symlink target must be refused and removed (B5)."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=5)
    real = downloader.get_nightly_target_path(BUILD_2_8_0, "real.zip", create=True)
    Path(real).write_bytes(b"real")
    link = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(real, link)
    except OSError:
        pytest.skip("Symlinks not supported")

    result = downloader.download_nightly_asset(entry, BUILD_2_8_0)
    assert result.success is False
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    assert result.error_type == ERROR_TYPE_VALIDATION
    # The symlink must have been removed.
    assert not os.path.islink(link)


def test_cleanup_nightly_removes_invalid_latest_pointer(downloader, tmp_path):
    """An invalid latest symlink (target removed) is cleaned up (B4)."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    keep = base / "2.8.0.aaaaaaa"
    gone = base / "2.8.0.bbbbbbb"
    keep.mkdir(parents=True)
    gone.mkdir(parents=True)
    (keep / "f.zip").write_bytes(b"x")
    (gone / "f.zip").write_bytes(b"x")
    # latest points at the directory that will be removed.
    latest = base / LATEST_POINTER_NAME
    try:
        os.symlink("2.8.0.bbbbbbb", str(latest))
    except OSError:
        pytest.skip("Symlinks not supported")

    downloader.config["FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP"] = 1
    cleanup = _require_method(downloader, "cleanup_superseded_nightlies")
    cleanup(current_build_id="2.8.0.aaaaaaa")

    # The invalid latest pointer (target removed) is gone.
    assert not latest.is_symlink()


# --- Existing-skip path now uses the validator ---------------------


def test_download_nightly_asset_skip_validates_full(downloader):
    """An existing valid asset is skipped; validation runs on the skip path (B2)."""
    entry = _make_nightly_listing()[4]  # rak4631 zip
    _write_valid_nightly_asset(downloader, BUILD_2_8_0, entry)

    result = downloader.download_nightly_asset(entry, BUILD_2_8_0)
    assert result.success is True
    assert getattr(result, "was_skipped", False) is True


def test_download_nightly_asset_skip_reDownloads_when_existing_invalid(downloader):
    """An existing invalid (wrong-size) asset is re-downloaded rather than silently accepted (B2)."""
    from fetchtastic.utils import calculate_sha256

    # Use a non-zip entry so exact-size content is trivial to produce.
    entry = _contents_entry("device-install.sh", size=5)
    target = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    # Existing file is wrong size (4 bytes vs expected 5) → validator rejects.
    Path(target).write_bytes(b"\0\0\0\0")

    def _fake_download(url, path):
        Path(path).write_bytes(b"abcde")
        save_file_hash(path, calculate_sha256(path) or "0" * 64)
        return True

    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=_fake_download,
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is True
    assert getattr(result, "was_skipped", False) is False


# --- Network failure stays retryable -------------------------------


def test_download_nightly_asset_network_failure_retryable(downloader):
    """A network failure during download must remain retryable (B2)."""
    import requests as _requests

    entry = _make_nightly_listing()[4]
    entry["expected_md5"] = "a" * 32
    with patch(
        "fetchtastic.download.firmware.download_file_with_retry",
        side_effect=_requests.RequestException("boom"),
    ):
        result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    assert result.success is False
    assert result.is_retryable is True
    from fetchtastic.constants import ERROR_TYPE_NETWORK

    assert result.error_type == ERROR_TYPE_NETWORK
    assert result.error_details == {"expected_md5": entry["expected_md5"]}


# --- Symlink cleanup: dangling links unlinked, external targets safe ---


def test_download_nightly_asset_dangling_symlink_unlinked(downloader):
    """A dangling symlink at the target is unlinked, never followed (cleanup gap 1)."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=5)
    link = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    # Dangling symlink: target path does not exist anywhere.
    outside = str(Path(link).parent / "does_not_exist.bin")
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("Symlinks not supported on this platform")
    assert os.path.islink(link) and not os.path.exists(link)  # dangling

    result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    # Rejected as validation failure; the dangling symlink is gone.
    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    assert result.success is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    assert not os.path.islink(link)
    # No file was written at the (non-existent) external target.
    assert not os.path.exists(outside)


def test_download_nightly_asset_symlink_external_sentinel_untouched(
    downloader, tmp_path
):
    """A symlink pointing outside the build tree is unlinked; the external file is untouched."""
    entry = _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=5)
    # Sentinel lives OUTSIDE the build directory tree.
    sentinel = tmp_path / "external_sentinel.bin"
    sentinel.write_bytes(b"original-untouched")
    link = downloader.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(str(sentinel), link)
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    result = downloader.download_nightly_asset(entry, BUILD_2_8_0)

    from fetchtastic.constants import ERROR_TYPE_VALIDATION

    assert result.success is False
    assert result.error_type == ERROR_TYPE_VALIDATION
    # The symlink (link only) is gone; the external sentinel is untouched.
    assert not os.path.islink(link)
    assert sentinel.read_bytes() == b"original-untouched"


# --- Retry validation failure removes hash metadata (cleanup gap 2) ---


def test_retry_nightly_wrong_size_removes_hash_and_legacy_sidecars(tmp_path):
    """Retry post-validation failure must remove target + current + legacy hash sidecars (gap 2)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator
    from fetchtastic.utils import get_hash_file_path, get_legacy_hash_file_path

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    # Canonical managed path so the retry revalidation accepts the target.
    target = fd.get_nightly_target_path(BUILD_2_8_0, "night.bin", create=True)
    Path(target).write_bytes(b"wrong-size")
    # Pre-create BOTH hash sidecars so we can assert they are removed.
    current_hash = get_hash_file_path(target)
    legacy_hash = get_legacy_hash_file_path(target)
    Path(current_hash).parent.mkdir(parents=True, exist_ok=True)
    Path(current_hash).write_text("aaaa  night.bin\n")
    Path(legacy_hash).write_text("bbbb  night.bin\n")
    assert os.path.exists(current_hash) and os.path.exists(legacy_hash)

    # Validation reports a size mismatch.
    fd._validate_nightly_asset = Mock(
        return_value=(False, "size mismatch: expected 100, got 10")
    )

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=100,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    with (
        patch.object(fd, "download", return_value=True),
        patch.object(fd, "verify", return_value=True),
    ):
        result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    # Target, current hash sidecar, and legacy hash sidecar all removed.
    assert not os.path.exists(target)
    assert not os.path.exists(current_hash)
    assert not os.path.exists(legacy_hash)


def test_retry_nightly_invalid_content_removes_hash_sidecars(tmp_path):
    """Retry validation failure for invalid content removes hash metadata (gap 2)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator
    from fetchtastic.utils import get_hash_file_path, get_legacy_hash_file_path

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    # Canonical managed path so the retry revalidation accepts the target.
    target = fd.get_nightly_target_path(BUILD_2_8_0, "night.bin", create=True)
    Path(target).write_bytes(b"content")
    current_hash = get_hash_file_path(target)
    legacy_hash = get_legacy_hash_file_path(target)
    Path(current_hash).parent.mkdir(parents=True, exist_ok=True)
    Path(current_hash).write_text("cccc  night.bin\n")
    Path(legacy_hash).write_text("dddd  night.bin\n")

    fd._validate_nightly_asset = Mock(
        return_value=(False, "hash/integrity verification failed")
    )

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=7,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    with (
        patch.object(fd, "download", return_value=True),
        patch.object(fd, "verify", return_value=True),
    ):
        result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    assert not os.path.exists(target)
    assert not os.path.exists(current_hash)
    assert not os.path.exists(legacy_hash)


# ==================================================================
# PC: Skip validation uses full _validate_nightly_asset
# ==================================================================


def test_should_process_nightly_returns_true_when_hash_missing(
    downloader, cache_manager
):
    """Same identity but a selected asset has no stored hash -> must process (re-validate)."""
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    get_path = _require_method(downloader, "get_nightly_target_path")
    # Write files with correct size but NO hash -> integrity check fails.
    for entry in selected:
        target = get_path(BUILD_2_8_0, entry["name"], create=True)
        Path(target).write_bytes(b"x" * entry.get("size", 1))

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


def test_should_process_nightly_returns_true_when_zip_corrupt(
    downloader, cache_manager
):
    """Same identity but a selected zip fails ZIP integrity -> must process."""
    from fetchtastic.utils import save_file_hash

    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    get_path = _require_method(downloader, "get_nightly_target_path")
    for entry in selected:
        target = get_path(BUILD_2_8_0, entry["name"], create=True)
        # Write corrupt bytes (not a valid zip) with correct size and a hash.
        data = b"\x00" * entry.get("size", 1)
        Path(target).write_bytes(data)
        save_file_hash(target, "a" * 64)

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


def test_should_process_nightly_returns_true_when_target_is_symlink(
    downloader, cache_manager
):
    """Same identity but a selected asset is a symlink -> must process."""
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    get_path = _require_method(downloader, "get_nightly_target_path")
    # Point the first selected asset at a symlink.
    first = selected[0]
    real = get_path(BUILD_2_8_0, "real.bin", create=True)
    Path(real).write_bytes(b"x" * first.get("size", 1))
    link = get_path(BUILD_2_8_0, first["name"], create=True)
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(real, link)
    except OSError:
        pytest.skip("Symlinks not supported")

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is True


def test_should_process_nightly_same_identity_all_valid_skips(
    downloader, cache_manager
):
    """Same identity and every selected asset passes _validate_nightly_asset -> skip."""
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entries = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(entries, BUILD_2_8_0)
    for entry in selected:
        _write_valid_nightly_asset(downloader, BUILD_2_8_0, entry)

    should = _require_method(downloader, "should_process_nightly")
    assert should(entries, BUILD_2_8_0) is False


def test_should_process_nightly_enforces_manifest_md5(downloader, cache_manager):
    """Same-build validation must pass the upstream MD5 into the validator."""
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    entry = {
        "name": f"firmware-tbeam-{BUILD_2_8_0}.bin",
        "size": 123,
        "type": "file",
        "expected_md5": "a" * 32,
    }
    target = str(Path(cache_manager.cache_dir) / entry["name"])
    downloader.get_nightly_target_path = Mock(return_value=target)
    downloader._validate_nightly_asset = Mock(return_value=(True, ""))

    assert downloader.should_process_nightly([], BUILD_2_8_0, selected=[entry]) is False
    downloader._validate_nightly_asset.assert_called_once_with(
        target, entry["name"], 123, expected_md5=entry["expected_md5"]
    )


# ==================================================================
# PC: Transaction reporting state machine
# ==================================================================


def test_nightly_run_state_unchecked_by_default(tmp_path):
    """A fresh orchestrator reports UNCHECKED nightly state."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    assert orch.nightly_run_state == NightlyRunState.UNCHECKED


def test_nightly_run_state_already_complete_when_should_process_false(tmp_path, caplog):
    """should_process_nightly False runs maintenance and sets MAINTENANCE_ONLY."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    # Selection is computed before should_process; provide a non-empty set so
    # the orchestrator proceeds to the maintenance branch (a real selection
    # would do the same when EXTRACT_PATTERNS matches device files).
    fd.get_selected_nightly_assets = Mock(return_value=[listing[0], listing[4]])
    fd.should_process_nightly = Mock(return_value=False)
    orch._handle_download_result = Mock()
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd.repair_nightly_executable_metadata = Mock(return_value=0)

    import logging as _logging

    with caplog.at_level(_logging.INFO, logger="fetchtastic"):
        orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.MAINTENANCE_ONLY
    assert orch.latest_firmware_nightly_build_id is None
    # INFO users must see the nightly outcome on the common up-to-date path.
    assert any(
        record.levelno == _logging.INFO
        and f"Firmware-nightly build {BUILD_2_8_0} is up to date."
        in record.getMessage()
        for record in caplog.records
    )


def test_nightly_run_state_attempted_incomplete_on_partial_failure(tmp_path):
    """Partial asset failure sets ATTEMPTED_INCOMPLETE (not FINALIZED)."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    asset1, asset2 = listing[0], listing[4]
    fd.get_selected_nightly_assets = Mock(return_value=[asset1, asset2])
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        side_effect=[
            DownloadResult(
                success=True,
                release_tag=BUILD_2_8_0,
                file_path=str(tmp_path / "a"),
                download_url="http://x",
                file_size=1,
                file_type=ftype,
            ),
            DownloadResult(
                success=False,
                release_tag=BUILD_2_8_0,
                file_path=str(tmp_path / "b"),
                download_url="http://y",
                file_size=1,
                file_type=ftype,
            ),
        ]
    )
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.ATTEMPTED_INCOMPLETE
    assert orch.latest_firmware_nightly_build_id is None


def test_nightly_run_state_finalized_on_full_success(tmp_path):
    """All assets valid + tracking persists sets FINALIZED_WITH_DOWNLOAD + run-scoped build-id."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    selected = [listing[0], listing[4]]
    fd.get_selected_nightly_assets = Mock(return_value=selected)
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")

    def _make_result(entry, _build_id=None):
        return DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / entry["name"]),
            download_url=entry.get("download_url") or entry.get("browser_download_url"),
            file_size=1,
            file_type=ftype,
            was_skipped=False,
        )

    fd.download_nightly_asset = Mock(side_effect=_make_result)
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD
    assert orch.latest_firmware_nightly_build_id == BUILD_2_8_0


def test_nightly_run_state_finalization_failure_is_attempted_incomplete(tmp_path):
    """Tracking failure during finalization sets ATTEMPTED_INCOMPLETE, not FINALIZED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    selected = [listing[0]]
    fd.get_selected_nightly_assets = Mock(return_value=selected)
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        return_value=DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "x"),
            download_url="http://x",
            file_size=1,
            file_type=ftype,
        )
    )
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=False)
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.ATTEMPTED_INCOMPLETE
    assert orch.latest_firmware_nightly_build_id is None


def test_post_retry_finalization_sets_finalized(tmp_path):
    """Post-retry reconciliation that finalizes sets FINALIZED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    listing = _make_nightly_listing()
    asset1 = listing[0]
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    orch.download_results = [
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "a"),
            download_url=asset1["download_url"],
            file_size=1,
            file_type=ftype,
        )
    ]
    orch._pending_nightly_build_id = BUILD_2_8_0
    orch._pending_nightly_entries = [asset1]
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._finalize_nightly_transaction_if_complete()

    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD


# ==================================================================
# PC: Retry path revalidation
# ==================================================================


def test_retry_nightly_rejects_invalid_build_id(tmp_path):
    """A release_tag that is not a build-id is rejected non-retryable, no download."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.download = Mock()
    fd.verify = Mock()

    failed = DownloadResult(
        success=False,
        release_tag="../../etc/passwd",
        file_path=Path(str(tmp_path / "x")),
        download_url="http://x",
        file_size=1,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    fd.download.assert_not_called()


def test_retry_nightly_rejects_non_canonical_target(tmp_path):
    """A file_path that differs from the canonical managed target is rejected."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.download = Mock()
    fd.verify = Mock()

    # A path outside the managed nightly tree.
    rogue = str(tmp_path / "rogue.bin")
    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(rogue),
        download_url="http://x",
        file_size=1,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    fd.download.assert_not_called()


def test_retry_nightly_rejects_symlink_target_before_download(tmp_path):
    """A symlinked canonical target is removed and rejected before download."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    name = "firmware-rak4631-2.8.0.f52e2ea.zip"
    real = fd.get_nightly_target_path(BUILD_2_8_0, "real.bin", create=True)
    Path(real).write_bytes(b"real")
    link = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    if os.path.exists(link):
        os.remove(link)
    try:
        os.symlink(real, link)
    except OSError:
        pytest.skip("Symlinks not supported")

    fd.download = Mock()
    fd.verify = Mock()

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(link),
        download_url="http://x",
        file_size=5,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    fd.download.assert_not_called()
    assert not os.path.islink(link)


def test_retry_nightly_chmods_sh_after_validation(tmp_path):
    """A retried .sh nightly asset regains executable mode only after validation."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    name = "device-install.sh"
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)

    def _fake_download(url, path):
        Path(path).write_bytes(b"payload")
        return True

    fd.download = Mock(side_effect=_fake_download)
    fd.verify = Mock(return_value=True)
    fd._validate_nightly_asset = Mock(return_value=(True, ""))

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=7,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is True
    import stat as _stat

    mode = _stat.S_IMODE(os.stat(target).st_mode)
    assert mode & 0o111, "executable bit should be set for *.sh after retry validation"


def test_retry_nightly_passes_expected_md5_to_validator(tmp_path):
    """Retry revalidation preserves and enforces the manifest-provided MD5."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    name = "firmware-tbeam-2.8.0.f52e2ea.bin"
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    expected_md5 = "c" * 32
    fd.download = Mock(return_value=True)
    fd.verify = Mock(return_value=True)
    fd._validate_nightly_asset = Mock(return_value=(True, ""))

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=7,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
        error_details={"expected_md5": expected_md5},
    )
    result = orch._retry_single_failure(failed)

    assert result.success is True
    fd._validate_nightly_asset.assert_called_once_with(
        target, name, 7, expected_md5=expected_md5
    )


def test_retry_failure_preserves_expected_md5_metadata(tmp_path):
    """A failed retry keeps MD5 metadata for the next retry attempt."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    name = "firmware-tbeam-2.8.0.f52e2ea.bin"
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    details = {"expected_md5": "d" * 32}
    fd.download = Mock(return_value=False)
    fd.verify = Mock(return_value=True)

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=7,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
        error_details=details,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.error_details == details


def test_retry_nightly_validation_failure_removes_target_and_hash(tmp_path):
    """A retried nightly asset that fails validation is removed with its hash metadata."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator
    from fetchtastic.utils import get_hash_file_path, get_legacy_hash_file_path

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader

    name = "firmware-rak4631-2.8.0.f52e2ea.zip"
    target = fd.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_bytes(b"bad")
    current_hash = get_hash_file_path(target)
    legacy_hash = get_legacy_hash_file_path(target)
    Path(current_hash).parent.mkdir(parents=True, exist_ok=True)
    Path(current_hash).write_text("aaaa  x\n")
    Path(legacy_hash).write_text("bbbb  x\n")

    fd.download = Mock(return_value=True)
    fd.verify = Mock(return_value=True)
    fd._validate_nightly_asset = Mock(return_value=(False, "size mismatch"))

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(target),
        download_url="http://x",
        file_size=100,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    assert not os.path.exists(target)
    assert not os.path.exists(current_hash)
    assert not os.path.exists(legacy_hash)


# ==================================================================
# PC: Pipeline independence
# ==================================================================


def test_stable_error_does_not_suppress_nightly(tmp_path):
    """A stable-stage error must not prevent nightly from running."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    # Force stable discovery to raise.
    orch._ensure_firmware_releases = Mock(
        side_effect=__import__("requests").RequestException("stable boom")
    )
    nightly_called = Mock()
    orch._process_firmware_nightlies = nightly_called

    orch._process_firmware_downloads()

    nightly_called.assert_called_once()


def test_empty_stable_does_not_suppress_nightly(tmp_path):
    """An empty stable release list must not prevent nightly from running."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    orch._ensure_firmware_releases = Mock(return_value=[])
    nightly_called = Mock()
    orch._process_firmware_nightlies = nightly_called

    orch._process_firmware_downloads()

    nightly_called.assert_called_once()


def test_nightly_error_does_not_break_stable(tmp_path):
    """A nightly-stage error must not break already-completed stable work."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    # Stable succeeds (no releases to download), nightly raises internally.
    orch._ensure_firmware_releases = Mock(return_value=[])
    fd.fetch_firmware_nightlies = Mock(
        side_effect=__import__("requests").RequestException("nightly boom")
    )

    # Must not raise.
    orch._process_firmware_downloads()


# ==================================================================
# PC: Latest pointer validated on every cleanup
# ==================================================================


def test_cleanup_validates_latest_pointer_with_zero_removals(tmp_path):
    """A dangling latest pointer is removed even when no build dirs are removed."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    keep = base / "2.8.0.aaaaaaa"
    keep.mkdir(parents=True)
    (keep / "f.zip").write_bytes(b"x")
    # latest points at a name that exists but is the only retained dir (zero removals).
    latest = base / LATEST_POINTER_NAME
    try:
        os.symlink("2.8.0.aaaaaaa", str(latest))
    except OSError:
        pytest.skip("Symlinks not supported")

    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP": 1,
    }
    from fetchtastic.download.cache import CacheManager

    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    removed = dl.cleanup_superseded_nightlies(current_build_id="2.8.0.aaaaaaa")

    # No build dirs removed, but the valid retained latest is preserved.
    assert removed == 0
    assert latest.is_symlink()


def test_cleanup_removes_dangling_latest_with_no_candidates(tmp_path):
    """A dangling latest is removed even when there are no build candidates at all."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    base.mkdir(parents=True)
    latest = base / LATEST_POINTER_NAME
    try:
        os.symlink("2.8.0.deleted", str(latest))
    except OSError:
        pytest.skip("Symlinks not supported")

    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP": 1,
    }
    from fetchtastic.download.cache import CacheManager

    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    removed = dl.cleanup_superseded_nightlies()

    assert removed == 0
    assert not latest.is_symlink()


def test_cleanup_preserves_non_symlink_latest(tmp_path):
    """A non-symlink latest entry is never removed by cleanup."""
    nightly_dir_name = _require_constant("FIRMWARE_NIGHTLIES_DIR_NAME", "nightlies")
    base = tmp_path / "downloads" / FIRMWARE_DIR_NAME / nightly_dir_name
    keep = base / "2.8.0.aaaaaaa"
    keep.mkdir(parents=True)
    (keep / "f.zip").write_bytes(b"x")
    # A regular file named 'latest' (non-symlink).
    latest = base / LATEST_POINTER_NAME
    latest.write_text("not a symlink")

    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "FIRMWARE_NIGHTLY_VERSIONS_TO_KEEP": 1,
    }
    from fetchtastic.download.cache import CacheManager

    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    dl.cleanup_superseded_nightlies(current_build_id="2.8.0.aaaaaaa")

    assert latest.exists()
    assert latest.read_text() == "not a symlink"


# ==================================================================
# PC: Unified managed-path resolver — non-write mode safety
# ==================================================================


def test_get_nightly_target_path_non_write_rejects_symlinked_download_dir(tmp_path):
    """Non-write mode must reject a symlinked DOWNLOAD_DIR (not silently trust it)."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))

    real_downloads = tmp_path / "real_downloads"
    real_downloads.mkdir()
    link_downloads = tmp_path / "downloads"
    try:
        os.symlink(str(real_downloads), str(link_downloads))
    except OSError:
        pytest.skip("Symlinks not supported")

    dl.download_dir = str(link_downloads)
    with pytest.raises(ValueError, match="symlink ancestor"):
        dl.get_nightly_target_path(BUILD_2_8_0, "firmware.zip", create=False)


def test_get_nightly_target_path_non_write_rejects_symlinked_firmware_parent(
    tmp_path,
):
    """Non-write mode must reject a symlinked firmware/ parent."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))

    firmware_real = tmp_path / "downloads" / "real_firmware"
    firmware_real.mkdir(parents=True)
    firmware_link = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    try:
        os.symlink(str(firmware_real), str(firmware_link))
    except OSError:
        pytest.skip("Symlinks not supported")

    with pytest.raises(ValueError, match="symlink ancestor"):
        dl.get_nightly_target_path(BUILD_2_8_0, "firmware.zip", create=False)


def test_get_nightly_target_path_non_write_rejects_multi_component_name(tmp_path):
    """Non-write mode must reject a multi-component asset name (path traversal)."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    with pytest.raises(ValueError):
        dl.get_nightly_target_path(BUILD_2_8_0, "../../etc/passwd", create=False)


def test_get_nightly_target_path_non_write_rejects_symlinked_target(tmp_path):
    """Non-write mode must reject a symlinked target."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))

    build_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies" / BUILD_2_8_0
    build_dir.mkdir(parents=True)
    real_file = build_dir / "real.bin"
    real_file.write_bytes(b"x")
    link = build_dir / "firmware.zip"
    try:
        os.symlink(str(real_file), str(link))
    except OSError:
        pytest.skip("Symlinks not supported")

    with pytest.raises(ValueError, match="symlink"):
        dl.get_nightly_target_path(BUILD_2_8_0, "firmware.zip", create=False)


def test_get_nightly_target_path_non_write_allows_missing_root(tmp_path):
    """Non-write mode must return the path (not raise) when the root is simply missing."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    path = dl.get_nightly_target_path(BUILD_2_8_0, "firmware.zip", create=False)
    assert path.endswith(os.path.join("nightlies", BUILD_2_8_0, "firmware.zip"))
    # Nothing was created.
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    assert not nightly_root.exists()


# ==================================================================
# PC: Source failures — fetch_firmware_nightlies propagates errors
# ==================================================================


def test_fetch_firmware_nightlies_propagates_request_exception(tmp_path):
    """Source RequestException must propagate, not collapse to empty list."""
    import requests as _requests

    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    dl.cache_manager.get_nightly_index = Mock(
        side_effect=_requests.RequestException("boom")
    )
    with pytest.raises(_requests.RequestException):
        dl.fetch_firmware_nightlies()


def test_fetch_firmware_nightlies_propagates_oserror(tmp_path):
    """Source OSError must propagate, not collapse to empty list."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    dl.cache_manager.get_nightly_index = Mock(side_effect=OSError("boom"))
    with pytest.raises(OSError):
        dl.fetch_firmware_nightlies()


def test_fetch_firmware_nightlies_disabled_returns_empty(tmp_path):
    """Disabled makes no call and returns empty list."""
    config = _make_config(tmp_path, CHECK_FIRMWARE_NIGHTLIES=False)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    dl.cache_manager.get_nightly_index = Mock()
    result = dl.fetch_firmware_nightlies()
    assert result == []
    dl.cache_manager.get_nightly_index.assert_not_called()


def test_fetch_firmware_nightlies_empty_success_returns_empty(tmp_path):
    """An empty-but-valid listing returns empty list (distinct from error)."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    # Empty index.json (404 or no candidate) — no further fetches happen.
    dl.cache_manager.get_nightly_index = Mock(return_value={})
    dl.cache_manager.get_nightly_release_manifest = Mock(return_value={})
    dl.cache_manager.get_nightly_target_manifest = Mock(return_value={})
    result = dl.fetch_firmware_nightlies()
    assert result == []
    dl.cache_manager.get_nightly_release_manifest.assert_not_called()
    dl.cache_manager.get_nightly_target_manifest.assert_not_called()


# ==================================================================
# PC: Coherent generation — get_nightly_build_id strict validation
# ==================================================================


def test_get_nightly_build_id_dedupes_exact_duplicates(downloader):
    """Exact duplicate manifest entries are deduplicated, not rejected."""
    listing = _make_nightly_listing()
    # Duplicate the manifest entry.
    listing.append(_contents_entry(MANIFEST_2_8_0, size=45_000))
    build_id = downloader.get_nightly_build_id(listing)
    assert build_id == BUILD_2_8_0


def test_get_nightly_build_id_rejects_multiple_unique(downloader):
    """Multiple unique build-ids raise ValueError (ambiguous generation)."""
    listing = _make_nightly_listing(BUILD_2_8_0)
    other_build = "2.8.1.abcdef0"
    listing.append(_contents_entry(f"firmware-{other_build}.json", size=45_000))
    with pytest.raises(ValueError, match="multiple unique build-ids"):
        downloader.get_nightly_build_id(listing)


def test_get_nightly_build_id_nonempty_no_manifest_raises(downloader):
    """A nonempty listing with no manifest raises ValueError (malformed generation)."""
    listing = [
        _contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip", size=1_200_000),
        _contents_entry("device-install.sh", size=12_000),
    ]
    with pytest.raises(ValueError, match="no release-level manifest"):
        downloader.get_nightly_build_id(listing)


def test_get_nightly_build_id_empty_listing_returns_none(downloader):
    """An empty listing returns None (no candidate published yet, not an error)."""
    assert downloader.get_nightly_build_id([]) is None


# ==================================================================
# PC: Reporting state — CHECK_FAILED, MAINTENANCE_ONLY, FINALIZED_WITH_DOWNLOAD
# ==================================================================


def test_nightly_run_state_check_failed_on_source_error(tmp_path):
    """A source fetch error sets CHECK_FAILED, not ATTEMPTED_INCOMPLETE."""
    import requests as _requests

    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(
        side_effect=_requests.RequestException("source boom")
    )
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    assert orch.latest_firmware_nightly_build_id is None


def test_nightly_run_state_check_failed_on_malformed_listing(tmp_path):
    """A nonempty listing with no manifest sets CHECK_FAILED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(
        return_value=[_contents_entry("firmware-rak4631-2.8.0.f52e2ea.zip")]
    )
    fd.get_nightly_build_id = Mock(return_value=None)
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED


def test_nightly_run_state_check_failed_on_ambiguous_generation(tmp_path):
    """Multiple unique build-ids set CHECK_FAILED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=_make_nightly_listing())
    fd.get_nightly_build_id = Mock(side_effect=ValueError("ambiguous"))
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED


def test_nightly_run_state_maintenance_only_on_all_skipped(tmp_path):
    """All assets valid + tracking persisted + all was_skipped → MAINTENANCE_ONLY."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    listing = _make_nightly_listing()
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    selected = [listing[0], listing[4]]
    fd.get_selected_nightly_assets = Mock(return_value=selected)
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")

    def _make_skipped(entry, _build_id=None):
        return DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / entry["name"]),
            download_url=entry.get("download_url") or entry.get("browser_download_url"),
            file_size=1,
            file_type=ftype,
            was_skipped=True,
        )

    fd.download_nightly_asset = Mock(side_effect=_make_skipped)
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.MAINTENANCE_ONLY
    assert orch.latest_firmware_nightly_build_id == BUILD_2_8_0


def test_nightly_maintenance_runs_cleanup_pointer_chmod(tmp_path):
    """Already-complete build runs retention/pointer/chmod, not tracking rewrite."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    # Selection is computed before should_process; provide a non-empty set so
    # the orchestrator reaches the maintenance branch.
    fd.get_selected_nightly_assets = Mock(return_value=[listing[0], listing[4]])
    fd.should_process_nightly = Mock(return_value=False)
    orch._handle_download_result = Mock()
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd.repair_nightly_executable_metadata = Mock(return_value=0)
    fd.update_nightly_tracking = Mock(return_value=True)

    orch._process_firmware_nightlies()

    fd.cleanup_superseded_nightlies.assert_called_once_with(BUILD_2_8_0)
    fd.recreate_latest_pointer_for_nightly.assert_called_once_with(BUILD_2_8_0)
    fd.repair_nightly_executable_metadata.assert_called_once()
    # Tracking must NOT be rewritten during maintenance.
    fd.update_nightly_tracking.assert_not_called()


# ==================================================================
# PC: repair_nightly_executable_metadata
# ==================================================================


def test_repair_nightly_executable_metadata_chmods_valid_sh(tmp_path):
    """A valid .sh asset without exec bit gets chmodded; no redownload."""
    config = _make_config(tmp_path, EXTRACT_PATTERNS=["device-"])
    dl = _seed_device_patterns(
        FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    )
    target = dl.get_nightly_target_path(BUILD_2_8_0, "device-install.sh", create=True)
    Path(target).write_bytes(b"#!/bin/sh\necho hi\n")
    # Store a hash so verify_file_integrity passes.
    from fetchtastic.utils import get_hash_file_path

    hash_path = get_hash_file_path(target)
    Path(hash_path).parent.mkdir(parents=True, exist_ok=True)
    import hashlib

    digest = hashlib.sha256(b"#!/bin/sh\necho hi\n").hexdigest()
    Path(hash_path).write_text(f"{digest}  device-install.sh\n")

    manifest_entry = _contents_entry(f"firmware-{BUILD_2_8_0}.json")
    entry = _contents_entry("device-install.sh", size=len(b"#!/bin/sh\necho hi\n"))
    repaired = dl.repair_nightly_executable_metadata(
        BUILD_2_8_0, [manifest_entry, entry]
    )

    assert repaired == 1
    import stat as _stat

    mode = _stat.S_IMODE(os.stat(target).st_mode)
    assert mode & 0o111


def test_repair_nightly_executable_metadata_never_chmods_bat(tmp_path):
    """A valid .bat flasher helper is left with a non-executable mode."""
    config = _make_config(tmp_path, EXTRACT_PATTERNS=["device-"])
    dl = _seed_device_patterns(
        FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    )
    content = b"@echo off\r\necho flash\r\n"
    target = dl.get_nightly_target_path(BUILD_2_8_0, "device-install.bat", create=True)
    Path(target).write_bytes(content)
    from fetchtastic.utils import get_hash_file_path

    hash_path = get_hash_file_path(target)
    Path(hash_path).parent.mkdir(parents=True, exist_ok=True)
    import hashlib

    digest = hashlib.sha256(content).hexdigest()
    Path(hash_path).write_text(f"{digest}  device-install.bat\n")

    manifest_entry = _contents_entry(f"firmware-{BUILD_2_8_0}.json")
    entry = _contents_entry("device-install.bat", size=len(content))
    repaired = dl.repair_nightly_executable_metadata(
        BUILD_2_8_0, [manifest_entry, entry]
    )

    assert repaired == 0
    import stat as _stat

    mode = _stat.S_IMODE(os.stat(target).st_mode)
    assert not (mode & 0o111)


def test_repair_nightly_executable_metadata_skips_invalid(tmp_path):
    """An invalid .sh asset is not chmodded."""
    config = _make_config(tmp_path, EXTRACT_PATTERNS=["device-"])
    dl = _seed_device_patterns(
        FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    )
    target = dl.get_nightly_target_path(BUILD_2_8_0, "device-install.sh", create=True)
    Path(target).write_bytes(b"bad")
    manifest_entry = _contents_entry(f"firmware-{BUILD_2_8_0}.json")
    entry = _contents_entry("device-install.sh", size=100)
    repaired = dl.repair_nightly_executable_metadata(
        BUILD_2_8_0, [manifest_entry, entry]
    )
    assert repaired == 0


def test_repair_nightly_executable_metadata_enforces_md5(tmp_path):
    """A hash-sidecar-valid .sh asset whose manifest MD5 differs is not chmodded.

    Every other validation path (skip, download, finalize, retry) enforces the
    published expected_md5; the repair path must not be the one place a
    content-swapped asset passes validation and gets its exec bit restored.
    """
    config = _make_config(tmp_path, EXTRACT_PATTERNS=["device-"])
    dl = _seed_device_patterns(
        FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    )
    content = b"#!/bin/sh\necho hi\n"
    target = dl.get_nightly_target_path(BUILD_2_8_0, "device-install.sh", create=True)
    Path(target).write_bytes(content)
    # Store a matching hash sidecar so verify_file_integrity passes…
    from fetchtastic.utils import get_hash_file_path

    hash_path = get_hash_file_path(target)
    Path(hash_path).parent.mkdir(parents=True, exist_ok=True)
    import hashlib

    digest = hashlib.sha256(content).hexdigest()
    Path(hash_path).write_text(f"{digest}  device-install.sh\n")

    manifest_entry = _contents_entry(f"firmware-{BUILD_2_8_0}.json")
    # …but publish a manifest MD5 for different content.
    wrong_md5 = hashlib.md5(b"different bytes", usedforsecurity=False).hexdigest()
    entry = {
        **_contents_entry("device-install.sh", size=len(content)),
        "expected_md5": wrong_md5,
    }

    repaired = dl.repair_nightly_executable_metadata(
        BUILD_2_8_0, [manifest_entry, entry]
    )

    assert repaired == 0
    import stat as _stat

    mode = _stat.S_IMODE(os.stat(target).st_mode)
    assert not (mode & 0o111)


def test_repair_nightly_executable_metadata_skips_non_sh(tmp_path):
    """A valid .uf2 asset is never chmodded."""
    config = _make_config(tmp_path, EXTRACT_PATTERNS=["rak4631-"])
    dl = _seed_device_patterns(
        FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    )
    manifest_entry = _contents_entry(f"firmware-{BUILD_2_8_0}.json")
    entry = _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2", size=100)
    repaired = dl.repair_nightly_executable_metadata(
        BUILD_2_8_0, [manifest_entry, entry]
    )
    assert repaired == 0


# ==================================================================
# PC: recreate_latest_pointer_for_nightly
# ==================================================================


def test_recreate_latest_pointer_creates_missing(tmp_path):
    """A missing latest pointer is created for a valid build."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    build_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies" / BUILD_2_8_0
    build_dir.mkdir(parents=True)
    (build_dir / "firmware.zip").write_bytes(b"x")

    result = dl.recreate_latest_pointer_for_nightly(BUILD_2_8_0)
    assert result is True
    link = (
        tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies" / LATEST_POINTER_NAME
    )
    assert link.is_symlink()


def test_recreate_latest_pointer_preserves_non_symlink(tmp_path):
    """A non-symlink latest entry is preserved, not overwritten."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    latest = nightly_root / LATEST_POINTER_NAME
    latest.write_text("not a symlink")

    result = dl.recreate_latest_pointer_for_nightly(BUILD_2_8_0)
    assert result is False
    assert latest.read_text() == "not a symlink"


# ==================================================================
# PC: CLI summary — comment 1 (incomplete/failure local summary)
# ==================================================================


def test_cli_summary_nightly_check_failed_emits_message(tmp_path):
    """Zero downloads + no asset failures + CHECK_FAILED emits a local summary."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.cli_integration import DownloadCLIIntegration

    integration = DownloadCLIIntegration()
    integration.config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    integration.orchestrator = Mock()
    integration.orchestrator.nightly_run_state = NightlyRunState.CHECK_FAILED
    integration.orchestrator.latest_firmware_nightly_build_id = None
    integration.orchestrator.wifi_skipped = False
    integration.orchestrator.release_check_failed = False
    integration.orchestrator.pipeline_lock_skipped = False
    integration.orchestrator.download_results = []
    integration.orchestrator.failed_downloads = []
    integration.orchestrator.available_new_firmware_versions = []
    integration.orchestrator.available_new_client_app_versions = []
    integration.orchestrator.get_latest_versions = Mock(return_value={})

    mock_log = Mock()
    with (
        patch(
            "fetchtastic.download.cli_integration.send_new_releases_available_notification"
        ),
        patch("fetchtastic.download.cli_integration.send_up_to_date_notification"),
        patch(
            "fetchtastic.download.cli_integration.get_api_request_summary",
            return_value={},
        ),
    ):
        integration.log_download_results_summary(
            logger_override=mock_log,
            elapsed_seconds=1.0,
            downloaded_firmwares=[],
            downloaded_client_apps=[],
            failed_downloads=[],
            latest_firmware_version="",
            latest_client_app_version="",
        )

    logged = " ".join(str(c) for c in mock_log.info.call_args_list)
    assert "nightly check failed" in logged.lower()


def test_cli_summary_nightly_incomplete_emits_message(tmp_path):
    """Zero downloads + no asset failures + ATTEMPTED_INCOMPLETE emits a local summary."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.cli_integration import DownloadCLIIntegration

    integration = DownloadCLIIntegration()
    integration.config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    integration.orchestrator = Mock()
    integration.orchestrator.nightly_run_state = NightlyRunState.ATTEMPTED_INCOMPLETE
    integration.orchestrator.latest_firmware_nightly_build_id = None
    integration.orchestrator.wifi_skipped = False
    integration.orchestrator.release_check_failed = False
    integration.orchestrator.pipeline_lock_skipped = False
    integration.orchestrator.download_results = []
    integration.orchestrator.failed_downloads = []
    integration.orchestrator.available_new_firmware_versions = []
    integration.orchestrator.available_new_client_app_versions = []
    integration.orchestrator.get_latest_versions = Mock(return_value={})

    mock_log = Mock()
    with (
        patch(
            "fetchtastic.download.cli_integration.send_new_releases_available_notification"
        ),
        patch("fetchtastic.download.cli_integration.send_up_to_date_notification"),
        patch(
            "fetchtastic.download.cli_integration.get_api_request_summary",
            return_value={},
        ),
    ):
        integration.log_download_results_summary(
            logger_override=mock_log,
            elapsed_seconds=1.0,
            downloaded_firmwares=[],
            downloaded_client_apps=[],
            failed_downloads=[],
            latest_firmware_version="",
            latest_client_app_version="",
        )

    logged = " ".join(str(c) for c in mock_log.info.call_args_list)
    assert "incomplete" in logged.lower()


def test_cli_summary_maintenance_only_allows_up_to_date(tmp_path):
    """MAINTENANCE_ONLY does NOT suppress the up-to-date message."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.cli_integration import DownloadCLIIntegration

    integration = DownloadCLIIntegration()
    integration.config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    integration.orchestrator = Mock()
    integration.orchestrator.nightly_run_state = NightlyRunState.MAINTENANCE_ONLY
    integration.orchestrator.latest_firmware_nightly_build_id = BUILD_2_8_0
    integration.orchestrator.wifi_skipped = False
    integration.orchestrator.release_check_failed = False
    integration.orchestrator.pipeline_lock_skipped = False
    integration.orchestrator.download_results = []
    integration.orchestrator.failed_downloads = []
    integration.orchestrator.available_new_firmware_versions = []
    integration.orchestrator.available_new_client_app_versions = []
    integration.orchestrator.get_latest_versions = Mock(return_value={})

    mock_log = Mock()
    with (
        patch(
            "fetchtastic.download.cli_integration.send_up_to_date_notification"
        ) as mock_uptodate,
        patch(
            "fetchtastic.download.cli_integration.get_api_request_summary",
            return_value={},
        ),
    ):
        integration.log_download_results_summary(
            logger_override=mock_log,
            elapsed_seconds=1.0,
            downloaded_firmwares=[],
            downloaded_client_apps=[],
            failed_downloads=[],
            latest_firmware_version="",
            latest_client_app_version="",
        )

    logged = " ".join(str(c) for c in mock_log.info.call_args_list)
    assert "up to date" in logged.lower()
    mock_uptodate.assert_called_once()


# ==================================================================
# PC: Helper extraction — _derive_firmware_prerelease_admission_floor
# ==================================================================


def test_derive_admission_floor_returns_none_for_missing_release(tmp_path):
    """Missing latest firmware release returns (None, None)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    orch.firmware_downloader.get_latest_release_tag = Mock(return_value=None)

    clean, expected = orch._derive_firmware_prerelease_admission_floor(None)
    assert clean is None
    assert expected is None


def test_derive_admission_floor_returns_values_for_valid_release(tmp_path):
    """A valid release tag returns (clean_tag, expected_version)."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    orch.firmware_downloader.get_latest_release_tag = Mock(return_value="v2.7.18")

    clean, expected = orch._derive_firmware_prerelease_admission_floor("v2.7.18")
    assert clean is not None
    assert expected is not None


def test_derive_admission_floor_used_by_cleanup_deleted_prereleases(tmp_path):
    """_cleanup_deleted_prereleases routes through the shared helper."""
    from unittest.mock import patch as _patch

    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    orch.firmware_downloader.get_latest_release_tag = Mock(return_value="v2.7.18")

    with _patch.object(
        orch, "_derive_firmware_prerelease_admission_floor", return_value=(None, None)
    ) as mock_helper:
        orch._cleanup_deleted_prereleases()
        mock_helper.assert_called_once_with("v2.7.18")


# ==================================================================
# PC: is_nightly_complete — build_id validation
# ==================================================================


def test_is_nightly_complete_rejects_invalid_build_id(downloader):
    """An invalid build_id returns False without touching the filesystem."""
    assert downloader.is_nightly_complete("../../../etc") is False
    assert downloader.is_nightly_complete("") is False
    assert downloader.is_nightly_complete("not-a-build-id") is False


def test_is_nightly_complete_rejects_symlinked_build_dir(tmp_path):
    """A symlinked build directory returns False."""
    config = _make_config(tmp_path)
    dl = FirmwareReleaseDownloader(config, CacheManager(cache_dir=str(tmp_path / "c")))
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    real_build = nightly_root / "real_build"
    real_build.mkdir()
    (real_build / "f.zip").write_bytes(b"x")
    link = nightly_root / BUILD_2_8_0
    try:
        os.symlink(str(real_build), str(link))
    except OSError:
        pytest.skip("Symlinks not supported")

    assert dl.is_nightly_complete(BUILD_2_8_0) is False


# ==================================================================
# PC P1-1: Coherent build-aware selection (no mixed generations)
# ==================================================================


def _make_mixed_generation_listing() -> list[dict]:
    """A listing with files from two build generations."""
    return [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", size=45_000),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2", size=490_000),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.mt.json", size=3_200),
        _contents_entry("device-install.sh", size=12_000),
        # Stale generation entries.
        _contents_entry(f"firmware-{_STALE_BUILD}.json", size=44_000),
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.uf2", size=485_000),
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.mt.json", size=3_100),
    ]


def test_get_selected_nightly_assets_rejects_mixed_generation(downloader):
    """Only the current build's assets are selected; stale generation excluded."""
    listing = _make_mixed_generation_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    # Current build manifest + rak4631 direct files are selected.
    assert f"firmware-{BUILD_2_8_0}.json" in names
    assert any(BUILD_2_8_0 in n and n.endswith(".uf2") for n in names)
    # Stale generation entries are never selected.
    assert not any(_STALE_BUILD in n for n in names)
    # Per-device manifests matching the current build ARE selected (direct-file
    # publication includes them; they carry the per-device file inventory).
    assert any(
        n.endswith(".mt.json") and BUILD_2_8_0 in n and "rak4631" in n for n in names
    )


def test_get_selected_nightly_assets_excludes_stale_zip_even_if_pattern_matches(
    downloader,
):
    """A stale file matching the pattern is excluded (different build token).

    With only a stale device file present (no current-build non-release
    match), selection fails closed: never returns the manifest alone.
    """
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.uf2"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    # Fail-closed: only the manifest would survive; no eligible non-release
    # entry means an empty selection.
    assert names == []


def test_get_selected_nightly_assets_includes_matching_per_device_manifest(downloader):
    """A per-device manifest matching the extraction pattern IS selected.

    Direct-file publication includes per-device ``*.mt.json`` manifests that
    carry the device file inventory; they are selected when their filename
    matches an extraction pattern (not excluded as in the old ZIP-centric
    behavior).
    """
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.mt.json"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert f"firmware-{BUILD_2_8_0}.json" in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.mt.json" in names


def test_get_selected_nightly_assets_build_agnostic_helper_eligible(downloader):
    """A build-agnostic helper (no build token) is eligible under patterns."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry("device-install.sh"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["device-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert "device-install.sh" in names
    assert f"firmware-{BUILD_2_8_0}.json" in names


def test_get_selected_nightly_assets_deterministic_order(downloader):
    """Selection is sorted alphabetically and deduplicated by name."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry("device-install.sh"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),  # duplicate
        _contents_entry("bleota-c3.bin"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["device-", "bleota"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert names == sorted(names)
    assert len(names) == len(set(names))


def test_get_selected_nightly_assets_rejects_invalid_build_id(downloader):
    """An invalid build_id yields an empty selection."""
    listing = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    assert select(listing, "../../../etc") == []
    assert select(listing, "") == []


def test_should_process_nightly_uses_build_aware_set(downloader, cache_manager):
    """should_process_nightly skips only when the build-aware set is complete."""
    listing = _make_nightly_listing()
    # Track the current build so should_process_nightly checks same-identity.
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    for entry in selected:
        _write_valid_nightly_asset(downloader, BUILD_2_8_0, entry)

    should = _require_method(downloader, "should_process_nightly")
    assert should(listing, BUILD_2_8_0) is False


def test_orch_nightly_mixed_generation_selects_only_current(tmp_path):
    """Orchestrator with stale-generation assets downloads only current build.

    The listing has one manifest (BUILD_2_8_0) but also stale direct files
    from a previous generation (no manifest for the stale build). The
    build-aware selector must exclude the stale files even if they match the
    extraction pattern.
    """
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", size=45_000),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2", size=490_000),
        # Stale direct file from a previous generation (no manifest for this build).
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.uf2", size=485_000),
    ]
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.should_process_nightly = Mock(return_value=True)

    downloaded_names: list[str] = []

    def _fake_download(entry, build_id):
        downloaded_names.append(entry["name"])
        target = fd.get_nightly_target_path(build_id, entry["name"], create=True)
        Path(target).write_bytes(b"payload")
        # Store hash so validation passes.
        import hashlib

        from fetchtastic.utils import get_hash_file_path

        digest = hashlib.sha256(b"payload").hexdigest()
        hash_path = get_hash_file_path(target)
        Path(hash_path).parent.mkdir(parents=True, exist_ok=True)
        Path(hash_path).write_text(f"{digest}  {entry['name']}\n")
        return DownloadResult(
            success=True,
            release_tag=build_id,
            file_path=Path(target),
            download_url=entry.get("download_url"),
            file_size=len(b"payload"),
            file_type=getattr(
                constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"
            ),
        )

    fd.download_nightly_asset = Mock(side_effect=_fake_download)
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    # Only current-build assets were downloaded; stale zip excluded.
    assert all(_STALE_BUILD not in n for n in downloaded_names)
    assert any(BUILD_2_8_0 in n for n in downloaded_names)
    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD


# ==================================================================
# PC P1-2: Cleanup boundary — ancestor validation
# ==================================================================


def test_cleanup_nightly_rejects_symlinked_download_dir(downloader, tmp_path):
    """A symlinked DOWNLOAD_DIR returns 0 without scanning or deleting."""
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    build_dir = nightly_root / BUILD_2_8_0
    build_dir.mkdir()
    (build_dir / "f.zip").write_bytes(b"x")

    # Replace download_dir with a symlink.
    real_downloads = tmp_path / "downloads"
    link_downloads = tmp_path / "link_downloads"
    try:
        os.symlink(str(real_downloads), str(link_downloads))
    except OSError:
        pytest.skip("Symlinks not supported")
    downloader.config["DOWNLOAD_DIR"] = str(link_downloads)

    removed = downloader.cleanup_superseded_nightlies(BUILD_2_8_0)
    assert removed == 0
    assert build_dir.exists()


def test_cleanup_nightly_rejects_symlinked_firmware_parent(downloader, tmp_path):
    """A symlinked firmware/ parent returns 0 without deleting."""
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    build_dir = nightly_root / BUILD_2_8_0
    build_dir.mkdir()
    (build_dir / "f.zip").write_bytes(b"x")

    firmware_dir = tmp_path / "downloads" / FIRMWARE_DIR_NAME
    link_firmware = tmp_path / "downloads" / "link_firmware"
    try:
        os.symlink(str(firmware_dir), str(link_firmware))
    except OSError:
        pytest.skip("Symlinks not supported")
    # Point DOWNLOAD_DIR at parent so firmware/ is the symlink.
    downloader.config["DOWNLOAD_DIR"] = str(tmp_path / "downloads")
    # Monkey-patch FIRMWARE_DIR_NAME lookup by replacing the dir structure.
    # Actually simpler: just swap firmware/ itself for a symlink.
    import shutil as _shutil

    _shutil.rmtree(str(firmware_dir))
    os.symlink(str(tmp_path / "real_firmware"), str(firmware_dir))
    (tmp_path / "real_firmware").mkdir()

    removed = downloader.cleanup_superseded_nightlies(BUILD_2_8_0)
    assert removed == 0


def test_cleanup_nightly_path_swap_parent_before_cleanup(downloader, tmp_path):
    """Replacing the nightlies parent immediately before cleanup is safe.

    A path-swap (replace the nightlies directory with a symlink to an
    external dir right before cleanup) must not delete anything outside.
    """
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    build_dir = nightly_root / BUILD_2_8_0
    build_dir.mkdir()
    (build_dir / "f.zip").write_bytes(b"x")

    # External dir with sensitive content.
    external = tmp_path / "external"
    external.mkdir()
    (external / "important.txt").write_bytes(b"do-not-delete")

    # Swap: replace nightlies with a symlink to external.
    import shutil as _shutil

    _shutil.rmtree(str(nightly_root))
    try:
        os.symlink(str(external), str(nightly_root))
    except OSError:
        pytest.skip("Symlinks not supported")

    removed = downloader.cleanup_superseded_nightlies(BUILD_2_8_0)
    assert removed == 0
    # External content is untouched.
    assert (external / "important.txt").exists()
    assert (external / "important.txt").read_bytes() == b"do-not-delete"


# ==================================================================
# PC P2-1: Source response — malformed entries fail closed
# ==================================================================


def test_fetch_firmware_nightlies_empty_is_valid(downloader, mock_cache_manager):
    """None/{} from the index is a valid empty listing, not an error."""
    mock_cache_manager.get_nightly_index.return_value = {}
    mock_cache_manager.get_nightly_release_manifest.return_value = {}
    mock_cache_manager.get_nightly_target_manifest.return_value = {}
    downloader.cache_manager = mock_cache_manager
    assert downloader.fetch_firmware_nightlies() == []


def test_fetch_firmware_nightlies_non_dict_target_skips(downloader, mock_cache_manager):
    """A non-dict target in the release manifest is skipped, not fatal."""
    # Put the bad target first so it is processed before a well-formed
    # sibling — the per-target check happens before the manifest fetch,
    # but only for the *current* target.
    mock_cache_manager.get_nightly_index.return_value = _make_nightly_index_body()
    mock_cache_manager.get_nightly_release_manifest.return_value = {
        "version": BUILD_2_8_0,
        "targets": ["not-a-dict", {"board": "tbeam", "platform": "esp32"}],
    }
    mock_cache_manager.get_nightly_target_manifest.side_effect = (
        lambda target_id, **_: _make_nightly_target_bodies(boards=("tbeam",))[target_id]
    )
    downloader.cache_manager = mock_cache_manager
    entries = downloader.fetch_firmware_nightlies()
    names = [e["name"] for e in entries]
    assert f"firmware-tbeam-{BUILD_2_8_0}.bin" in names


def test_fetch_firmware_nightlies_invalid_target_id_skips(
    downloader, mock_cache_manager
):
    """A target without a 'board' key is skipped; run continues."""
    mock_cache_manager.get_nightly_index.return_value = _make_nightly_index_body()
    mock_cache_manager.get_nightly_release_manifest.return_value = {
        "version": BUILD_2_8_0,
        "targets": [{"platform": "esp32"}],  # no 'board'
    }
    mock_cache_manager.get_nightly_target_manifest.return_value = {}
    downloader.cache_manager = mock_cache_manager
    assert downloader.fetch_firmware_nightlies() == []


def test_fetch_firmware_nightlies_malformed_file_entry_skips(
    downloader, mock_cache_manager
):
    """A malformed files[] entry skips the variant (no partial file sets)."""
    mock_cache_manager.get_nightly_index.return_value = _make_nightly_index_body()
    mock_cache_manager.get_nightly_release_manifest.return_value = {
        "version": BUILD_2_8_0,
        "targets": [{"board": "tbeam", "platform": "esp32"}],
    }
    mock_cache_manager.get_nightly_target_manifest.return_value = {
        "version": BUILD_2_8_0,
        "files": [{"name": 123}],  # non-string name
    }
    downloader.cache_manager = mock_cache_manager
    assert downloader.fetch_firmware_nightlies() == []


def test_orch_nightly_malformed_source_sets_check_failed(tmp_path):
    """A malformed source response sets CHECK_FAILED, not UNCHECKED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(side_effect=ValueError("malformed"))
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    assert orch.latest_firmware_nightly_build_id is None


# ------------------------------------------------------------------
# Falsy index.json payloads: {} is a valid empty; every other falsy
# value ("", 0, False, (), set()) must fail closed.
# ------------------------------------------------------------------


def test_fetch_firmware_nightlies_none_returns_empty(downloader, mock_cache_manager):
    """None from the index layer is a valid empty result."""
    mock_cache_manager.get_nightly_index.return_value = None
    mock_cache_manager.get_nightly_release_manifest.return_value = {}
    mock_cache_manager.get_nightly_target_manifest.return_value = {}
    downloader.cache_manager = mock_cache_manager
    assert downloader.fetch_firmware_nightlies() == []


def test_fetch_firmware_nightlies_empty_dict_returns_empty(
    downloader, mock_cache_manager
):
    """{} from the index is a valid empty result (no candidate published yet)."""
    mock_cache_manager.get_nightly_index.return_value = {}
    mock_cache_manager.get_nightly_release_manifest.return_value = {}
    mock_cache_manager.get_nightly_target_manifest.return_value = {}
    downloader.cache_manager = mock_cache_manager
    assert downloader.fetch_firmware_nightlies() == []


@pytest.mark.parametrize(
    "value",
    ["", False, (), set(), ["not", "a", "dict"]],
    ids=["empty-str", "false", "empty-tuple", "empty-set", "non-dict-list"],
)
def test_fetch_firmware_nightlies_falsy_non_dict_raises(
    downloader, mock_cache_manager, value
):
    """A falsy/non-dict index.json raises ValueError (fail closed).

    Only ``None`` and ``{}`` are valid empty results at the index layer;
    every other falsy value (or a non-dict payload) is a malformed
    source response that must not be collapsed into a successful empty
    listing. (``{}`` is exercised separately in the ``empty_is_valid`` /
    ``empty_list_returns_empty`` tests above as the "no candidate
    published yet" path.)
    """
    mock_cache_manager.get_nightly_index.return_value = value
    mock_cache_manager.get_nightly_release_manifest.return_value = {}
    mock_cache_manager.get_nightly_target_manifest.return_value = {}
    downloader.cache_manager = mock_cache_manager
    with pytest.raises(ValueError, match="index.json"):
        downloader.fetch_firmware_nightlies()


def test_fetch_firmware_nightlies_valid_list_unchanged(downloader, mock_cache_manager):
    """A valid manifest chain returns the expected flat entry list."""
    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body()
    target_bodies = _make_nightly_target_bodies()
    mock_cache_manager.get_nightly_index.return_value = index_body
    mock_cache_manager.get_nightly_release_manifest.return_value = release_body
    mock_cache_manager.get_nightly_target_manifest.side_effect = (
        lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager = mock_cache_manager
    entries = downloader.fetch_firmware_nightlies()
    # Includes the release manifest + every file across every target +
    # one .mt.json per target + the synthetic helper-script entries
    # (commit-pinned).
    from fetchtastic.constants import FIRMWARE_NIGHTLY_HELPER_SCRIPTS

    expected_file_count = sum(
        sum(
            not item["name"].lower().endswith(".elf")
            for item in target_bodies[f"{t['board']}-{BUILD_2_8_0}"]["files"]
        )
        for t in release_body["targets"]
    )
    assert len(entries) == (
        expected_file_count
        + 1  # release manifest
        + len(release_body["targets"])  # one .mt.json per target
        + len(FIRMWARE_NIGHTLY_HELPER_SCRIPTS)
    )
    assert entries[0]["name"] == _release_manifest_name()


@pytest.mark.parametrize(
    "value",
    ["", False, ["not", "a", "dict"]],
    ids=["empty-str", "false", "non-dict-list"],
)
def test_orch_nightly_falsy_non_dict_sets_check_failed(tmp_path, value):
    """A falsy non-dict index.json sets CHECK_FAILED end-to-end.

    Note: ``{}`` from the index is a valid "no candidate published yet"
    state (the cache helper returns {} on 404), not malformed, so it
    produces UNCHECKED — not in this parametrize list.

    The real ``fetch_firmware_nightlies`` runs against a mocked source
    returning the malformed value; it raises ``ValueError``; the
    orchestrator catches it and marks the run ``CHECK_FAILED``. No fake
    asset failure is added, no build-id is recorded, and
    tracking/retention/latest-pointer finalization are never invoked.
    The ``CHECK_FAILED`` state is the signal ``cli_integration`` uses
    to suppress the generic "All assets are up to date" log and NTFY.
    """
    from fetchtastic.constants import (
        FILE_TYPE_FIRMWARE_NIGHTLY,
        NightlyRunState,
    )
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.cache_manager.get_nightly_index = Mock(return_value=value)
    fd.cache_manager.get_nightly_release_manifest = Mock(return_value={})
    fd.cache_manager.get_nightly_target_manifest = Mock(return_value={})
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    # No fake asset DownloadResult (success or failure) was added.
    assert not any(
        r.file_type == FILE_TYPE_FIRMWARE_NIGHTLY for r in orch.download_results
    )
    assert not any(
        r.file_type == FILE_TYPE_FIRMWARE_NIGHTLY for r in orch.failed_downloads
    )
    # build-id never recorded.
    assert orch.latest_firmware_nightly_build_id is None
    # Tracking, retention, latest-pointer finalization never invoked.
    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()


# ==================================================================
# PC P2-2: Retry mutation order — outside paths untouched
# ==================================================================


def test_retry_nightly_outside_regular_path_untouched(tmp_path):
    """An outside regular path is not touched; retry fails non-retryable."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.download = Mock()
    fd.verify = Mock()

    # An outside regular file.
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(str(outside)),
        download_url="http://x",
        file_size=1,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    fd.download.assert_not_called()
    # The outside file is untouched.
    assert outside.exists()
    assert outside.read_bytes() == b"secret"


def test_retry_nightly_outside_symlink_untouched(tmp_path):
    """An outside symlink path is not unlinked; retry fails non-retryable."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.download = Mock()
    fd.verify = Mock()

    # Create an outside symlink (not in the managed nightly tree).
    target = tmp_path / "target.bin"
    target.write_bytes(b"data")
    link = tmp_path / "rogue_link.bin"
    try:
        os.symlink(str(target), str(link))
    except OSError:
        pytest.skip("Symlinks not supported")

    failed = DownloadResult(
        success=False,
        release_tag=BUILD_2_8_0,
        file_path=Path(str(link)),
        download_url="http://x",
        file_size=1,
        file_type=getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"),
        is_retryable=True,
    )
    result = orch._retry_single_failure(failed)

    assert result.success is False
    assert result.is_retryable is False
    fd.download.assert_not_called()
    # The outside symlink is NOT removed — it was never proven canonical.
    assert os.path.islink(str(link))
    assert target.exists()


def test_retry_nightly_coherent_set_reconciliation(tmp_path):
    """Post-retry reconciliation finalizes when the coherent set is complete.

    A nightly download with one retryable failure stashes the pending
    transaction. After the failed asset is retried successfully (simulated
    by adding its success to download_results and removing the failure),
    _finalize_nightly_transaction_if_complete finalizes the build.
    """
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)

    selected = fd.get_selected_nightly_assets(listing, BUILD_2_8_0)
    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    failed_entry = selected[-1]

    # First pass: one asset fails (retryable), rest succeed.
    def _first_pass(entry, _build_id):
        target = fd.get_nightly_target_path(BUILD_2_8_0, entry["name"], create=True)
        if entry is failed_entry:
            return DownloadResult(
                success=False,
                release_tag=BUILD_2_8_0,
                file_path=Path(target),
                download_url=entry.get("download_url"),
                file_size=entry.get("size"),
                file_type=ftype,
                is_retryable=True,
                error_type=getattr(constants, "ERROR_TYPE_NETWORK", "network"),
            )
        Path(target).write_bytes(b"payload")
        return DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=Path(target),
            download_url=entry.get("download_url"),
            file_size=entry.get("size"),
            file_type=ftype,
        )

    fd.download_nightly_asset = Mock(side_effect=_first_pass)
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    # Transaction is pending (one failed asset).
    assert orch.nightly_run_state == NightlyRunState.ATTEMPTED_INCOMPLETE
    assert orch._pending_nightly_build_id == BUILD_2_8_0

    # Simulate retry success: remove the nightly failure, add a success result.
    orch.failed_downloads = [
        r for r in orch.failed_downloads if not (r.file_type == ftype and not r.success)
    ]
    # Write the file for the previously failed asset.
    target = fd.get_nightly_target_path(BUILD_2_8_0, failed_entry["name"], create=True)
    Path(target).write_bytes(b"payload")
    orch.download_results.append(
        DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=Path(target),
            download_url=failed_entry.get("download_url"),
            file_size=failed_entry.get("size"),
            file_type=ftype,
        )
    )

    # Reconciliation finalizes.
    orch._finalize_nightly_transaction_if_complete()

    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD
    fd.update_nightly_tracking.assert_called_once_with(BUILD_2_8_0)


# ==================================================================
# PC P2-3: is_nightly_complete — path/symlink safety
# ==================================================================


def test_is_nightly_complete_rejects_symlinked_ancestor(downloader, tmp_path):
    """A symlink in the ancestor chain returns False."""
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    nightly_root.mkdir(parents=True)
    build_dir = nightly_root / BUILD_2_8_0
    build_dir.mkdir()
    (build_dir / "f.zip").write_bytes(b"x")

    # Replace nightlies root with a symlink.
    import shutil as _shutil

    real_nightlies = tmp_path / "real_nightlies"
    real_nightlies.mkdir()
    _shutil.move(str(build_dir), str(real_nightlies / BUILD_2_8_0))
    _shutil.rmtree(str(nightly_root))
    try:
        os.symlink(str(real_nightlies), str(nightly_root))
    except OSError:
        pytest.skip("Symlinks not supported")

    assert downloader.is_nightly_complete(BUILD_2_8_0) is False


def test_is_nightly_complete_rejects_file_symlink_inside_build(downloader, tmp_path):
    """A symlink file inside the build dir is not counted as a real asset."""
    build_dir = downloader.get_nightly_target_path(BUILD_2_8_0, "real.bin", create=True)
    build_dir = os.path.dirname(build_dir)
    real_file = os.path.join(build_dir, "real.bin")
    Path(real_file).write_bytes(b"x")
    link_file = os.path.join(build_dir, "link.bin")
    try:
        os.symlink(real_file, link_file)
    except OSError:
        pytest.skip("Symlinks not supported")

    # The symlink should not be counted; but real.bin should make it True.
    assert downloader.is_nightly_complete(BUILD_2_8_0) is True

    # Now remove the real file — only the symlink remains.
    os.remove(real_file)
    assert downloader.is_nightly_complete(BUILD_2_8_0) is False


def test_is_nightly_complete_false_on_missing_root(downloader):
    """Missing nightly root returns False."""
    assert downloader.is_nightly_complete(BUILD_2_8_0) is False


def test_is_nightly_complete_does_not_create_directories(downloader, tmp_path):
    """is_nightly_complete never creates directories."""
    nightly_root = tmp_path / "downloads" / FIRMWARE_DIR_NAME / "nightlies"
    assert not nightly_root.exists()

    downloader.is_nightly_complete(BUILD_2_8_0)

    assert not nightly_root.exists()
    assert not (nightly_root / BUILD_2_8_0).exists()


# ==================================================================
# Direct-file selection / content / migration / integration coverage
# These tests lock the firmware-nightly flat direct-file publication
# contract: extraction patterns select per-device direct files,
# per-device manifests are validated and migrate cleanly, empty
# patterns fail closed, and the orchestrator surfaces accurate state.
# ==================================================================


def test_nightly_patterns_primary_extract_patterns(downloader):
    """EXTRACT_PATTERNS is the primary source for nightly selection."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["tbeam"]  # fallback ignored

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    # tbeam is the fallback, not used when EXTRACT_PATTERNS is set.
    assert not any("tbeam" in n for n in names)


def test_nightly_patterns_fallback_selected_prerelease_assets(downloader):
    """SELECTED_PRERELEASE_ASSETS is the fallback when EXTRACT_PATTERNS is absent."""
    listing = _make_nightly_listing()
    downloader.config.pop("EXTRACT_PATTERNS", None)
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_patterns_fallback_when_extract_malformed(downloader):
    """Malformed EXTRACT_PATTERNS (non-iterable) falls back to SELECTED_PRERELEASE_ASSETS."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = 42  # malformed (scalar int)
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_patterns_never_reads_selected_firmware_assets(downloader):
    """SELECTED_FIRMWARE_ASSETS (stable archive key) is never consulted for nightlies."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = []
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = []
    downloader.config["SELECTED_FIRMWARE_ASSETS"] = ["rak4631"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    # No EXTRACT_PATTERNS and no SELECTED_PRERELEASE_ASSETS → empty (fail-closed),
    # even though SELECTED_FIRMWARE_ASSETS is set.
    assert selected == []


def test_nightly_patterns_str_normalized(downloader):
    """A single string pattern is normalized to a one-element list."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = "rak4631-"

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_patterns_tuple_set_normalized(downloader):
    """Tuple/set patterns are normalized to an ordered list without mutation."""
    listing = _make_nightly_listing()
    original = {"rak4631-", "device-"}
    downloader.config["EXTRACT_PATTERNS"] = original

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert "device-install.sh" in names
    # The original set was not mutated.
    assert original == {"rak4631-", "device-"}


def test_nightly_empty_patterns_fail_closed(downloader):
    """Empty EXTRACT_PATTERNS and SELECTED_PRERELEASE_ASSETS → empty selection."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = []
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = []

    select = _require_method(downloader, "get_selected_nightly_assets")
    assert select(listing, BUILD_2_8_0) == []


def test_nightly_exclude_hex_pattern(downloader):
    """EXCLUDE_PATTERNS=['*.hex'] excludes .hex files."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["EXCLUDE_PATTERNS"] = ["*.hex"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert not any(n.endswith(".hex") for n in names)
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_exclude_underscore_variant(downloader):
    """EXCLUDE_PATTERNS=['*rak4631_*'] excludes underscore device variants."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["EXCLUDE_PATTERNS"] = ["*rak4631_*"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert not any("rak4631_" in n for n in names)
    assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_per_device_manifest_included_when_matching(downloader):
    """Matching per-device .mt.json is included in the selection."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["EXCLUDE_PATTERNS"] = ["*.hex", "*rak4631_*"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    expected_mt = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    assert expected_mt in names


def test_nightly_per_device_manifest_stale_excluded(downloader):
    """A stale per-device .mt.json (different build token) is excluded."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert not any(_STALE_BUILD in n and n.endswith(".mt.json") for n in names)


def test_nightly_stale_uf2_excluded_even_if_pattern_matches(downloader):
    """A stale .uf2 matching the pattern is excluded (different build token)."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert not any(_STALE_BUILD in n for n in names)


def test_nightly_release_manifest_always_included(downloader):
    """The release manifest is always included exactly once, regardless of patterns."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    manifest_count = names.count(MANIFEST_2_8_0)
    assert manifest_count == 1


def test_nightly_device_helper_included_when_device_pattern(downloader):
    """Flasher helpers are included when 'device-' pattern is present."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["device-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert "device-install.sh" in names
    assert "device-update.sh" in names
    assert "device-install.bat" in names
    assert "device-update.bat" in names


def test_nightly_mt_esp32_ota_included_when_mt_pattern(downloader):
    """mt-esp32-ota.bin is included when 'mt-' pattern is present."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["mt-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert "mt-esp32-ota.bin" in names


def test_nightly_littlefs_included_when_pattern_configured(downloader):
    """littlefs-* files are included when 'littlefs-' pattern is present."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["littlefs-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert any(n.startswith("littlefs-") for n in names)


def test_nightly_release_notes_not_auto_included(downloader):
    """release_notes.md is never auto-included."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert "release_notes.md" not in names


def test_nightly_duplicate_entries_deduped(downloader):
    """Exact duplicate entries (same name) are deduplicated."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),  # duplicate
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert names.count(MANIFEST_2_8_0) == 1


def test_nightly_alphabetical_ordering(downloader):
    """Selection is sorted alphabetically by name."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert names == sorted(names)


def test_nightly_ignores_directories_and_malformed(downloader):
    """Directory entries and malformed entries are ignored."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        {"name": f"firmware-rak4631-{BUILD_2_8_0}.uf2", "size": 100, "type": "file"},
        {"name": "subdir", "size": 0, "type": "dir"},  # directory
        {"size": 100, "type": "file"},  # missing name
        {"name": "", "size": 100},  # empty name
        "not a dict",
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]
    assert MANIFEST_2_8_0 in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names
    assert "subdir" not in names
    assert len(names) == 2


# --- Per-device manifest content validation ---


def _write_mt_json(
    path, *, version=BUILD_2_8_0, platformio_target="rak4631", files=None
):
    """Write a per-device manifest JSON to the given path."""
    if files is None:
        files = [{"name": f"firmware-rak4631-{version}.uf2"}]
    data = {
        "version": version,
        "platformioTarget": platformio_target,
        "files": files,
    }
    Path(path).write_text(json.dumps(data))


def test_validate_nightly_device_manifest_valid(downloader, tmp_path):
    """A valid per-device .mt.json passes validation."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    target = downloader.get_nightly_target_path(
        BUILD_2_8_0, f"firmware-rak4631-{BUILD_2_8_0}.mt.json", create=True
    )
    _write_mt_json(target)
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(
        target, f"firmware-rak4631-{BUILD_2_8_0}.mt.json", size
    )
    assert ok, f"expected valid, got: {reason}"


def test_validate_nightly_device_manifest_version_mismatch(downloader, tmp_path):
    """A per-device .mt.json with version != build_id fails validation."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    _write_mt_json(target, version="2.7.99.wrongid")
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(target, name, size)
    assert not ok
    assert "version" in reason.lower()


def test_validate_nightly_device_manifest_missing_platformio_target(
    downloader, tmp_path
):
    """A per-device .mt.json without platformioTarget fails validation."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps({"version": BUILD_2_8_0, "files": [{"name": "x.uf2"}]})
    )
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(target, name, size)
    assert not ok
    assert "platformiotarget" in reason.lower()


def test_validate_nightly_device_manifest_files_not_list(downloader, tmp_path):
    """A per-device .mt.json with files not a list fails validation."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps(
            {"version": BUILD_2_8_0, "platformioTarget": "rak4631", "files": "notalist"}
        )
    )
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(target, name, size)
    assert not ok
    assert "files" in reason.lower()


def test_validate_nightly_device_manifest_file_record_no_name(downloader, tmp_path):
    """A per-device .mt.json with a file record missing name fails validation."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps(
            {
                "version": BUILD_2_8_0,
                "platformioTarget": "rak4631",
                "files": [{"bytes": 100}],  # missing name
            }
        )
    )
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(target, name, size)
    assert not ok
    assert "name" in reason.lower()


def test_validate_nightly_device_manifest_invalid_json(downloader, tmp_path):
    """A per-device .mt.json that is not valid JSON fails validation non-retryable."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text("not json")
    save_file_hash(target, calculate_sha256(target) or "0" * 64)

    ok, reason = downloader._validate_nightly_asset(
        target, name, os.path.getsize(target)
    )
    assert not ok
    assert "json" in reason.lower()


def test_validate_nightly_release_manifest_still_validates(downloader, tmp_path):
    """Release-level manifest validation (valid JSON object) is preserved."""
    from fetchtastic.utils import calculate_sha256, save_file_hash

    target = downloader.get_nightly_target_path(
        BUILD_2_8_0, MANIFEST_2_8_0, create=True
    )
    Path(target).write_text(json.dumps({"version": BUILD_2_8_0, "targets": []}))
    save_file_hash(target, calculate_sha256(target) or "0" * 64)
    size = os.path.getsize(target)

    ok, reason = downloader._validate_nightly_asset(target, MANIFEST_2_8_0, size)
    assert ok, f"expected valid, got: {reason}"


# --- Orchestrator: empty patterns → CHECK_FAILED ---


def test_orch_nightly_empty_patterns_sets_check_failed(tmp_path):
    """Empty EXTRACT_PATTERNS → CHECK_FAILED (no fake result, no tracking)."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True, EXTRACT_PATTERNS=[])
    config["SELECTED_PRERELEASE_ASSETS"] = []
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=True)
    fd.download_nightly_asset = Mock()
    fd.update_nightly_tracking = Mock()

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    fd.download_nightly_asset.assert_not_called()
    fd.update_nightly_tracking.assert_not_called()


# --- Manifest-only migration (auto-repair) ---


def test_nightly_manifest_only_migration_backfills(tmp_path):
    """A manifest-only install backfills missing device files → FINALIZED_WITH_DOWNLOAD."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()

    # Track the current build (simulates a prior manifest-only install).
    tracking_path = fd.cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    # Write ONLY the release manifest as valid (the old manifest-only state).
    manifest_entry = _contents_entry(MANIFEST_2_8_0, size=45_000)
    _write_valid_nightly_asset(fd, BUILD_2_8_0, manifest_entry)

    # The corrected selected set includes device files that are missing → backfill.
    assert fd.should_process_nightly(listing, BUILD_2_8_0) is True

    # Simulate download: skip valid manifest, write missing files.
    downloaded_any = False

    def _fake_download(entry, build_id):
        nonlocal downloaded_any
        target = fd.get_nightly_target_path(build_id, entry["name"], create=True)
        if os.path.exists(target):
            ok, _ = fd._validate_nightly_asset(target, entry["name"], entry.get("size"))
            if ok:
                # Manifest already valid → skipped.
                return DownloadResult(
                    success=True,
                    release_tag=build_id,
                    file_path=Path(target),
                    download_url=entry.get("download_url"),
                    file_size=entry.get("size"),
                    file_type=getattr(
                        constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"
                    ),
                    was_skipped=True,
                )
        # Write the missing file.
        _write_valid_nightly_asset(fd, build_id, entry)
        downloaded_any = True
        return DownloadResult(
            success=True,
            release_tag=build_id,
            file_path=Path(target),
            download_url=entry.get("download_url"),
            file_size=entry.get("size"),
            file_type=getattr(
                constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"
            ),
        )

    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.download_nightly_asset = Mock(side_effect=_fake_download)
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    # At least one device file was genuinely downloaded.
    assert downloaded_any
    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD


def test_nightly_migration_second_run_maintenance_only(tmp_path):
    """After migration, a second identical run → MAINTENANCE_ONLY."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()

    # Pre-write ALL selected assets as valid (simulates completed migration).
    selected = fd.get_selected_nightly_assets(listing, BUILD_2_8_0)
    for entry in selected:
        _write_valid_nightly_asset(fd, BUILD_2_8_0, entry)

    # Track the build (completed state).
    tracking_path = fd.cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd.repair_nightly_executable_metadata = Mock(return_value=0)

    orch._process_firmware_nightlies()

    # All selected assets valid + tracked → maintenance only.
    assert orch.nightly_run_state == NightlyRunState.MAINTENANCE_ONLY


def test_nightly_should_process_backfill_on_missing_device_file(
    downloader, cache_manager
):
    """should_process_nightly returns True when a device file is missing."""
    tracking_path = cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking_path).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking_path).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    listing = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    # Write only the release manifest (leave device files missing).
    manifest_entry = next(e for e in selected if e["name"] == MANIFEST_2_8_0)
    _write_valid_nightly_asset(downloader, BUILD_2_8_0, manifest_entry)

    should = _require_method(downloader, "should_process_nightly")
    assert should(listing, BUILD_2_8_0) is True


def test_nightly_transactional_download_live_shaped(tmp_path):
    """Full transactional download with live-shaped selection (smoke-shaped).

    A fresh orchestrator with nightlies enabled processes a live-shaped
    listing, downloads all selected assets, finalizes the transaction,
    tracks the build, and a second run is MAINTENANCE_ONLY.
    """
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)

    def _fake_download(entry, build_id):
        _write_valid_nightly_asset(fd, build_id, entry)
        return DownloadResult(
            success=True,
            release_tag=build_id,
            file_path=Path(
                fd.get_nightly_target_path(build_id, entry["name"], create=True)
            ),
            download_url=entry.get("download_url"),
            file_size=entry.get("size"),
            file_type=getattr(
                constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly"
            ),
        )

    fd.download_nightly_asset = Mock(side_effect=_fake_download)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()
    assert orch.nightly_run_state == NightlyRunState.FINALIZED_WITH_DOWNLOAD

    # Second run: all assets present and valid → MAINTENANCE_ONLY.
    orch2 = DownloadOrchestrator(config)
    fd2 = orch2.firmware_downloader
    _seed_device_patterns(fd2)
    fd2.fetch_firmware_nightlies = Mock(return_value=listing)
    fd2.cleanup_superseded_nightlies = Mock(return_value=0)
    fd2.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd2.repair_nightly_executable_metadata = Mock(return_value=0)

    orch2._process_firmware_nightlies()
    assert orch2.nightly_run_state == NightlyRunState.MAINTENANCE_ONLY


# ==================================================================
# PC: Fail-closed selection (PR #232 P1/P2 corrections)
# ==================================================================


def test_get_selected_nightly_assets_includes_live_rak4631_elf(downloader):
    """The live-shaped fixture's RAK4631 ELF is selected alongside the UF2."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    downloader.config["EXCLUDE_PATTERNS"] = ["*.hex", "*rak4631_*"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    elf_name = f"firmware-rak4631-{BUILD_2_8_0}.elf"
    assert elf_name in names
    # The stale-generation ELF is rejected.
    assert f"firmware-rak4631-{_STALE_BUILD}.elf" not in names


def test_get_selected_nightly_assets_excludes_stale_elf(downloader):
    """A stale ELF from a different generation is never selected."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
        _contents_entry(f"firmware-rak4631-{_STALE_BUILD}.elf"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert f"firmware-rak4631-{_STALE_BUILD}.elf" not in names
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names


@pytest.mark.parametrize(
    "entry_type",
    ["dir", "symlink", "submodule"],
)
def test_get_selected_nightly_assets_rejects_non_file_entries(downloader, entry_type):
    """Only GitHub Contents ``type == "file"`` entries are ever selected."""
    name = f"firmware-rak4631-{BUILD_2_8_0}.uf2"
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(name, entry_type=entry_type),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)

    # The non-file entry is rejected; with no eligible non-release file, the
    # manifest is also dropped (fail-closed — never manifest-only).
    assert selected == []


def test_get_selected_nightly_assets_unknown_type_rejected(downloader):
    """Unknown GitHub Contents ``type`` values are treated as non-file."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        # Weird type GitHub might add in the future — never selected.
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2", entry_type="blob"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    assert selected == []


def test_get_selected_nightly_assets_all_excluded_returns_empty(downloader):
    """EXCLUDE_PATTERNS that matches every non-manifest entry ⇒ empty."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    # Exclude every device file (uf2, hex, ota.zip, elf, mt.json).
    downloader.config["EXCLUDE_PATTERNS"] = ["*"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    assert selected == []


def test_get_selected_nightly_assets_release_manifest_must_have_companion(downloader):
    """A release manifest alone (no eligible device file) is never selected."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    assert selected == []


def test_get_selected_nightly_assets_manifest_included_exactly_once(downloader):
    """The release manifest is included exactly once when a companion exists."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        # Two exact-duplicate manifest entries (must dedupe to one).
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert names.count(f"firmware-{BUILD_2_8_0}.json") == 1
    assert f"firmware-rak4631-{BUILD_2_8_0}.uf2" in names


# ==================================================================
# PC: Pattern policy — absent vs malformed vs explicit empty
# ==================================================================


def test_nightly_patterns_explicit_empty_does_not_fallback(downloader):
    """An explicit empty EXTRACT_PATTERNS suppresses the prerelease fallback.

    A valid empty value (empty string, empty list/tuple/set/frozenset, or a
    whitespace-only collection) returns ``[]`` and never falls back to
    SELECTED_PRERELEASE_ASSETS — the user explicitly opted out.
    """
    listing = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")

    explicit_empties = [
        "",
        [],
        (),
        set(),
        frozenset(),
        ["   ", ""],
        ("  ", "\t"),
    ]
    for empty_value in explicit_empties:
        downloader.config["EXTRACT_PATTERNS"] = empty_value
        downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]
        selected = select(listing, BUILD_2_8_0)
        assert selected == [], (
            f"explicit empty EXTRACT_PATTERNS={empty_value!r} must not "
            "fall back to SELECTED_PRERELEASE_ASSETS"
        )


def test_nightly_patterns_absent_falls_back_to_prerelease(downloader):
    """When EXTRACT_PATTERNS is absent, SELECTED_PRERELEASE_ASSETS is used."""
    listing = _make_nightly_listing()
    del downloader.config["EXTRACT_PATTERNS"]
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    names = [e["name"] for e in selected]

    assert any("rak4631" in n and n.endswith(".uf2") for n in names)
    assert f"firmware-{BUILD_2_8_0}.json" in names


def test_nightly_patterns_none_falls_back_to_prerelease(downloader):
    """A None EXTRACT_PATTERNS is treated as absent → fallback."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = None
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    selected = select(listing, BUILD_2_8_0)
    assert any("rak4631" in e["name"] and e["name"].endswith(".uf2") for e in selected)


def test_nightly_patterns_unsupported_type_falls_back_with_warning(downloader, caplog):
    """An int/dict EXTRACT_PATTERNS falls back AND emits a warning."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = 42
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    import logging

    select = _require_method(downloader, "get_selected_nightly_assets")
    with caplog.at_level(logging.WARNING, logger="fetchtastic"):
        selected = select(listing, BUILD_2_8_0)

    assert any(
        "EXTRACT_PATTERNS" in rec.getMessage() and "unsupported" in rec.getMessage()
        for rec in caplog.records
    )
    assert any("rak4631" in e["name"] and e["name"].endswith(".uf2") for e in selected)


def test_nightly_patterns_set_and_frozenset_are_deterministic(downloader):
    """``set`` / ``frozenset`` EXTRACT_PATTERNS resolve deterministically."""
    listing = _make_nightly_listing()
    select = _require_method(downloader, "get_selected_nightly_assets")

    for collection in ({"rak4631-"}, frozenset({"rak4631-"})):
        downloader.config["EXTRACT_PATTERNS"] = collection
        downloader.config["SELECTED_PRERELEASE_ASSETS"] = []
        selected = select(listing, BUILD_2_8_0)
        names = [e["name"] for e in selected]
        assert names == sorted(names)
        assert any("rak4631" in n and n.endswith(".uf2") for n in names)


def test_nightly_patterns_does_not_mutate_input(downloader):
    """The configured EXTRACT_PATTERNS collection is never mutated."""
    listing = _make_nightly_listing()
    patterns = ["rak4631-", "rak4631-", "  ", "tbeam"]
    downloader.config["EXTRACT_PATTERNS"] = patterns
    snapshot = list(patterns)

    select = _require_method(downloader, "get_selected_nightly_assets")
    select(listing, BUILD_2_8_0)

    assert patterns == snapshot


# ==================================================================
# PC: Orchestrator — selected computed before should_process / maintenance
# ==================================================================


def test_orch_empty_selection_is_check_failed_before_maintenance(tmp_path):
    """Empty selection ⇒ CHECK_FAILED before should_process/maintenance.

    A tracked-but-empty/nonmatching build must never report
    MAINTENANCE_ONLY: there is no valid set to reconcile, so cleanup,
    pointer, and chmod maintenance never run.
    """
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.fetch_firmware_nightlies = Mock(return_value=_make_nightly_listing())
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    # Real selection with a non-matching pattern → empty.
    fd.config["EXTRACT_PATTERNS"] = ["nonexistent-device-"]
    _seed_device_patterns(fd)
    # If the orchestrator reached maintenance, these would be called.
    fd.should_process_nightly = Mock(return_value=False)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd.repair_nightly_executable_metadata = Mock(return_value=0)

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    fd.should_process_nightly.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.recreate_latest_pointer_for_nightly.assert_not_called()
    fd.repair_nightly_executable_metadata.assert_not_called()
    assert orch.latest_firmware_nightly_build_id is None


def test_orch_empty_selection_skips_when_tracked(tmp_path):
    """A tracked build with empty selection still fails closed (no MAINTENANCE_ONLY)."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.config["EXTRACT_PATTERNS"] = ["nonexistent-device-"]
    _seed_device_patterns(fd)

    # Pretend the build is fully tracked already.
    tracking = fd.cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    fd.fetch_firmware_nightlies = Mock(return_value=_make_nightly_listing())
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.should_process_nightly = Mock(return_value=False)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    fd.repair_nightly_executable_metadata = Mock(return_value=0)

    orch._process_firmware_nightlies()

    # Empty selection wins; even a tracked build cannot reach maintenance.
    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.recreate_latest_pointer_for_nightly.assert_not_called()
    fd.repair_nightly_executable_metadata.assert_not_called()


def test_orch_check_failed_on_no_manifest(tmp_path):
    """A nonempty listing without a release manifest ⇒ CHECK_FAILED."""
    from fetchtastic.constants import NightlyRunState
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    listing = [
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
        _contents_entry("device-install.sh"),
    ]
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    # Real get_nightly_build_id raises on a nonempty-no-manifest listing;
    # orchestrator's except clause converts that to CHECK_FAILED.
    fd.get_selected_nightly_assets = Mock(return_value=[])

    orch._process_firmware_nightlies()

    assert orch.nightly_run_state == NightlyRunState.CHECK_FAILED


def test_orch_no_tracking_advance_on_empty_selection(tmp_path):
    """Tracking must never advance when the selection is empty."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    fd.config["EXTRACT_PATTERNS"] = ["nonexistent-device-"]
    _seed_device_patterns(fd)

    fd.fetch_firmware_nightlies = Mock(return_value=_make_nightly_listing())
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)

    orch._process_firmware_nightlies()

    fd.update_nightly_tracking.assert_not_called()
    fd.cleanup_superseded_nightlies.assert_not_called()
    fd.update_latest_pointer_for_nightly.assert_not_called()
    assert orch.latest_firmware_nightly_build_id is None


# ==================================================================
# PC: Per-device manifest — exactly one valid build token
# ==================================================================


def test_validate_device_manifest_rejects_filename_without_token(tmp_path, downloader):
    """A device manifest filename with no build token is rejected."""
    name = "firmware-rak4631.mt.json"  # No version.hash token
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps({"version": BUILD_2_8_0, "platformioTarget": "rak4631", "files": []})
    )

    ok, reason = downloader._validate_nightly_device_manifest(target, name)
    assert ok is False
    assert "exactly one" in reason


def test_validate_device_manifest_rejects_two_distinct_tokens(tmp_path, downloader):
    """A device manifest filename with two distinct tokens is rejected."""
    name = f"firmware-rak4631-{BUILD_2_8_0}-{_STALE_BUILD}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps({"version": BUILD_2_8_0, "platformioTarget": "rak4631", "files": []})
    )

    ok, reason = downloader._validate_nightly_device_manifest(target, name)
    assert ok is False
    assert "exactly one" in reason


def test_validate_device_manifest_accepts_repeated_single_token(tmp_path, downloader):
    """A device manifest filename with the same token twice (deduped) is OK."""
    name = f"firmware-rak4631-{BUILD_2_8_0}-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps({"version": BUILD_2_8_0, "platformioTarget": "rak4631", "files": []})
    )

    ok, _reason = downloader._validate_nightly_device_manifest(target, name)
    assert ok is True


def test_validate_device_manifest_rejects_mismatched_version(tmp_path, downloader):
    """A JSON ``version`` not equal to the filename token is rejected."""
    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    Path(target).write_text(
        json.dumps(
            {"version": _STALE_BUILD, "platformioTarget": "rak4631", "files": []}
        )
    )

    ok, reason = downloader._validate_nightly_device_manifest(target, name)
    assert ok is False
    assert "version" in reason


def test_validate_device_manifest_preserves_existing_required_fields(
    tmp_path, downloader
):
    """Existing platformioTarget / files validation remains intact."""
    name = f"firmware-rak4631-{BUILD_2_8_0}.mt.json"
    target = downloader.get_nightly_target_path(BUILD_2_8_0, name, create=True)
    # Missing platformioTarget.
    Path(target).write_text(json.dumps({"version": BUILD_2_8_0, "files": []}))
    ok, reason = downloader._validate_nightly_device_manifest(target, name)
    assert ok is False
    assert "platformioTarget" in reason


# ==================================================================
# PC: Live RAK4631 ELF included in fixture (no fake archive assumption)
# ==================================================================


def test_fixture_contains_rak4631_elf_and_stale_elf():
    """The live-shaped fixture must include both a current and a stale ELF.

    Selection / exclusion contracts are locked against real ELF payloads,
    not fake archive assumptions.
    """
    listing = _make_nightly_listing()
    names = [e["name"] for e in listing]
    assert f"firmware-rak4631-{BUILD_2_8_0}.elf" in names
    assert f"firmware-rak4631-{_STALE_BUILD}.elf" in names


def test_fixture_elfs_are_type_file():
    """ELF entries in the fixture have GitHub Contents ``type == 'file'``."""
    listing = _make_nightly_listing()
    for entry in listing:
        if entry["name"].endswith(".elf"):
            assert entry["type"] == "file"


# ==================================================================
# PC: Setup-local safe display normalization
# ==================================================================


def test_setup_display_normalizer_handles_str_list_tuple_set_frozenset():
    """The setup-local normalizer handles every supported collection type."""
    from fetchtastic.setup_config import _normalize_display_patterns

    assert _normalize_display_patterns(None) == []
    assert _normalize_display_patterns("") == []
    assert _normalize_display_patterns("   ") == []
    assert _normalize_display_patterns("rak4631-") == ["rak4631-"]
    assert _normalize_display_patterns("  rak4631-  ") == ["rak4631-"]
    assert _normalize_display_patterns(["rak4631-", "tbeam"]) == ["rak4631-", "tbeam"]
    # Dedupe + trim.
    assert _normalize_display_patterns(["rak4631-", " rak4631- ", "tbeam"]) == [
        "rak4631-",
        "tbeam",
    ]
    assert _normalize_display_patterns(("a", "b", "a")) == ["a", "b"]
    # Sets are sorted for determinism.
    assert _normalize_display_patterns({"b", "a"}) == ["a", "b"]
    assert _normalize_display_patterns(frozenset({"b", "a"})) == ["a", "b"]
    # Unsupported types.
    assert _normalize_display_patterns(42) == []
    assert _normalize_display_patterns({"a": 1}) == []
    # All-or-nothing: any non-string member makes the whole collection
    # malformed → empty (no partial salvage, no fallback display).
    assert _normalize_display_patterns(["ok", 1, None, "ok"]) == []
    assert _normalize_display_patterns(("ok", 1)) == []
    assert _normalize_display_patterns({"ok", 1}) == []
    assert _normalize_display_patterns(frozenset({"ok", 1})) == []


def test_setup_display_normalizer_does_not_mutate_input():
    """The display normalizer never mutates the input collection."""
    from fetchtastic.setup_config import _normalize_display_patterns

    patterns = ["rak4631-", "  ", "tbeam", "rak4631-"]
    snapshot = list(patterns)
    _normalize_display_patterns(patterns)
    assert patterns == snapshot

    as_set = {"a", "b"}
    snapshot = set(as_set)
    _normalize_display_patterns(as_set)
    assert as_set == snapshot


# ==================================================================
# PC: get_nightly_build_id — only file manifests supply identity
# ==================================================================


@pytest.mark.parametrize("entry_type", ["dir", "symlink", "submodule"])
def test_get_nightly_build_id_ignores_non_file_manifest(downloader, entry_type):
    """A manifest-name entry with a non-file type cannot supply identity.

    A nonempty listing whose only manifest-name entry is a dir/symlink/
    submodule has no valid file manifest — the existing malformed-generation
    error (ValueError) fires and the orchestrator surfaces CHECK_FAILED.
    """
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type=entry_type),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    with pytest.raises(ValueError, match="no release-level manifest"):
        downloader.get_nightly_build_id(listing)


def test_get_nightly_build_id_non_file_manifest_in_nonempty_listing_raises(
    downloader,
):
    """Listing with only non-file manifest-name entries raises ValueError."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="dir"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="symlink"),
    ]
    with pytest.raises(ValueError, match="no release-level manifest"):
        downloader.get_nightly_build_id(listing)


def test_get_nightly_build_id_file_manifest_amidst_non_file(downloader):
    """A file manifest wins over non-file manifest-name entries."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="dir"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    assert downloader.get_nightly_build_id(listing) == BUILD_2_8_0


def test_get_nightly_build_id_duplicate_file_and_dir_manifest(downloader):
    """Duplicate file manifest deduped; non-file manifest-name entries ignored."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json"),
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="dir"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    assert downloader.get_nightly_build_id(listing) == BUILD_2_8_0


# ==================================================================
# PC: get_selected_nightly_assets — no payload-only transaction
# ==================================================================


def test_get_selected_nightly_assets_dir_manifest_blocks_payload_only(downloader):
    """A dir-type manifest + payloads → empty (no payload-only transaction).

    Selection independently requires exactly one file manifest for the chosen
    build plus ≥1 eligible non-release file. A non-file manifest is never
    selected and cannot serve as the build companion.
    """
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="dir"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    assert downloader.get_selected_nightly_assets(listing, BUILD_2_8_0) == []


def test_get_selected_nightly_assets_symlink_manifest_rejected(downloader):
    """A symlink manifest is rejected; payloads alone produce no transaction."""
    listing = [
        _contents_entry(f"firmware-{BUILD_2_8_0}.json", entry_type="symlink"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.elf"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    assert downloader.get_selected_nightly_assets(listing, BUILD_2_8_0) == []


def test_get_selected_nightly_assets_no_file_manifest_with_payloads_empty(downloader):
    """Absence of any file manifest + payloads → empty selection."""
    listing = [
        _contents_entry(f"firmware-rak4631-{BUILD_2_8_0}.uf2"),
    ]
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-"]
    assert downloader.get_selected_nightly_assets(listing, BUILD_2_8_0) == []


# ==================================================================
# PC: _resolve_extract_patterns — all-or-nothing collection policy
# ==================================================================


@pytest.mark.parametrize(
    "mixed",
    [
        ["rak4631-", 1],
        ("rak4631-", None),
        {"rak4631-", 42},
        frozenset({"rak4631-", 1}),
        ["a", [1]],
        [None],
        (1,),
    ],
)
def test_resolve_extract_patterns_mixed_collection_returns_none(mixed):
    """Any non-string member makes the whole collection malformed (None)."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    assert _resolve_extract_patterns(mixed) is None


@pytest.mark.parametrize(
    "valid",
    [
        "rak4631-",
        ["rak4631-", "tbeam"],
        ("rak4631-", "tbeam"),
        {"rak4631-", "tbeam"},
        frozenset({"rak4631-", "tbeam"}),
    ],
)
def test_resolve_extract_patterns_valid_all_string(valid):
    """All-string collections resolve to a nonempty deterministic list."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    result = _resolve_extract_patterns(valid)
    assert isinstance(result, list)
    assert all(isinstance(p, str) for p in result)
    assert "rak4631-" in result


@pytest.mark.parametrize("empty", ["", [], (), set(), frozenset(), ["   ", ""]])
def test_resolve_extract_patterns_explicit_empty(empty):
    """Valid all-string empties → [] (explicit opt-out, never None)."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    assert _resolve_extract_patterns(empty) == []


def test_resolve_extract_patterns_set_sorted_deterministic():
    """Sets/frozensets resolve to sorted order (no TypeError on mixed)."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    assert _resolve_extract_patterns({"b", "a"}) == ["a", "b"]
    assert _resolve_extract_patterns(frozenset({"c", "a", "b"})) == ["a", "b", "c"]


@pytest.mark.parametrize("scalar", [None, 42, 3.14, {"a": 1}])
def test_resolve_extract_patterns_unsupported_returns_none(scalar):
    """Unsupported scalars/mappings/None → None (caller may fall back)."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    assert _resolve_extract_patterns(scalar) is None


def test_resolve_extract_patterns_does_not_mutate():
    """The input collection is never mutated."""
    from fetchtastic.download.firmware import _resolve_extract_patterns

    patterns = ["rak4631-", "rak4631-", "  ", "tbeam"]
    snapshot = list(patterns)
    _resolve_extract_patterns(patterns)
    assert patterns == snapshot


def test_nightly_patterns_mixed_collection_falls_back_with_warning(downloader, caplog):
    """A mixed-type EXTRACT_PATTERNS falls back AND emits a warning."""
    import logging

    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["rak4631-", 1]
    downloader.config["SELECTED_PRERELEASE_ASSETS"] = ["rak4631-"]

    select = _require_method(downloader, "get_selected_nightly_assets")
    with caplog.at_level(logging.WARNING, logger="fetchtastic"):
        selected = select(listing, BUILD_2_8_0)

    assert any(
        "EXTRACT_PATTERNS" in rec.getMessage() and "malformed" in rec.getMessage()
        for rec in caplog.records
    )
    # Fell back to SELECTED_PRERELEASE_ASSETS.
    assert any("rak4631" in e["name"] and e["name"].endswith(".uf2") for e in selected)


# ==================================================================
# PC: setup display — mixed collections warn + no partial display
# ==================================================================


def test_setup_display_normalizer_mixed_collection_warns(caplog):
    """Mixed collections → [] + warning, no partial salvage."""
    import logging

    from fetchtastic.setup_config import _normalize_display_patterns

    with caplog.at_level(logging.WARNING, logger="fetchtastic"):
        result = _normalize_display_patterns(["ok", 1, None])

    assert result == []
    assert any("non-string" in rec.getMessage() for rec in caplog.records)


def test_setup_display_normalizer_mixed_set_no_typeerror():
    """Mixed-type set/frozenset validated before sort — no TypeError."""
    from fetchtastic.setup_config import _normalize_display_patterns

    assert _normalize_display_patterns({"ok", 1, None}) == []
    assert _normalize_display_patterns(frozenset({"ok", 1})) == []


# ==================================================================
# PC: selected-set reuse — single compute through process/maintenance
# ==================================================================


def test_should_process_nightly_selected_param_skips_recompute(
    downloader, cache_manager
):
    """When ``selected`` is supplied, should_process_nightly does not recompute."""
    listing = _make_nightly_listing()
    # Seed tracking to match → same-identity validation path (not short-circuit).
    tracking = downloader.cache_manager.get_cache_file_path(
        constants.LATEST_FIRMWARE_NIGHTLY_JSON_FILE
    )
    Path(tracking).parent.mkdir(parents=True, exist_ok=True)
    Path(tracking).write_text(json.dumps({"build_id": BUILD_2_8_0}))

    selected = downloader.get_selected_nightly_assets(listing, BUILD_2_8_0)
    assert selected  # sanity

    downloader.get_selected_nightly_assets = Mock(return_value=selected)

    downloader.should_process_nightly(listing, BUILD_2_8_0, selected=selected)

    downloader.get_selected_nightly_assets.assert_not_called()


def test_repair_nightly_executable_metadata_selected_param_skips_recompute(
    downloader, tmp_path
):
    """When ``selected`` is supplied, repair does not recompute."""
    listing = _make_nightly_listing()
    selected = downloader.get_selected_nightly_assets(listing, BUILD_2_8_0)
    assert selected

    downloader.get_selected_nightly_assets = Mock(return_value=selected)
    downloader.repair_nightly_executable_metadata(
        BUILD_2_8_0, listing, selected=selected
    )

    downloader.get_selected_nightly_assets.assert_not_called()


def test_orch_selector_called_once_maintenance(tmp_path):
    """Maintenance run computes the selected set exactly once."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)

    # Wrap the real selector so we count calls while still producing a real set.
    real_select = fd.get_selected_nightly_assets
    fd.get_selected_nightly_assets = Mock(side_effect=real_select)

    # Maintenance path: tracked build → should_process returns False.
    fd.should_process_nightly = Mock(return_value=False)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.recreate_latest_pointer_for_nightly = Mock(return_value=True)
    real_repair = fd.repair_nightly_executable_metadata
    fd.repair_nightly_executable_metadata = Mock(side_effect=real_repair)

    orch._process_firmware_nightlies()

    # Exactly ONE selection computation for the whole maintenance run.
    fd.get_selected_nightly_assets.assert_called_once()
    # repair received the precomputed set via the selected kwarg.
    repair_kwargs = fd.repair_nightly_executable_metadata.call_args.kwargs
    assert "selected" in repair_kwargs
    assert repair_kwargs["selected"] is not None


def test_orch_selector_called_once_fresh_run(tmp_path):
    """Fresh run (untracked build) computes the selected set exactly once."""
    from fetchtastic.download.orchestrator import DownloadOrchestrator

    config = _make_config(tmp_path, SAVE_FIRMWARE=True)
    orch = DownloadOrchestrator(config)
    fd = orch.firmware_downloader
    _seed_device_patterns(fd)
    listing = _make_nightly_listing()
    fd.fetch_firmware_nightlies = Mock(return_value=listing)
    fd.get_nightly_build_id = Mock(return_value=BUILD_2_8_0)

    real_select = fd.get_selected_nightly_assets
    fd.get_selected_nightly_assets = Mock(side_effect=real_select)

    ftype = getattr(constants, "FILE_TYPE_FIRMWARE_NIGHTLY", "firmware_nightly")
    fd.download_nightly_asset = Mock(
        return_value=DownloadResult(
            success=True,
            release_tag=BUILD_2_8_0,
            file_path=str(tmp_path / "x.bin"),
            download_url="http://x",
            file_size=1,
            file_type=ftype,
        )
    )
    fd.get_nightly_target_path = Mock(return_value=str(tmp_path / "x.bin"))
    fd._validate_nightly_asset = Mock(return_value=(True, ""))
    fd.update_nightly_tracking = Mock(return_value=True)
    fd.cleanup_superseded_nightlies = Mock(return_value=0)
    fd.update_latest_pointer_for_nightly = Mock(return_value=True)
    orch._handle_download_result = Mock()

    orch._process_firmware_nightlies()

    fd.get_selected_nightly_assets.assert_called_once()


def test_orch_config_mutation_cannot_alter_repair_set(downloader, tmp_path):
    """After precompute, mutating EXTRACT_PATTERNS cannot change repair's set."""
    listing = _make_nightly_listing()
    downloader.config["EXTRACT_PATTERNS"] = ["device-"]
    selected = downloader.get_selected_nightly_assets(listing, BUILD_2_8_0)
    # Sanity: the original selection includes device-install.sh.
    assert any(e["name"] == "device-install.sh" for e in selected)

    # Mutate config to a non-matching pattern AFTER selection.
    downloader.config["EXTRACT_PATTERNS"] = ["nonexistent-device-"]
    # If repair recomputed, it would call the selector and get an empty set.
    downloader.get_selected_nightly_assets = Mock(return_value=[])

    examined_names: list[str] = []
    original_validate = downloader._validate_nightly_asset

    def _spy(target: str, name: str, size: Any, **kwargs: Any) -> tuple:
        examined_names.append(name)
        return original_validate(target, name, size, **kwargs)

    downloader._validate_nightly_asset = _spy
    downloader.repair_nightly_executable_metadata(
        BUILD_2_8_0, listing, selected=selected
    )

    # It examined device-install.sh from the ORIGINAL selection, proving
    # the precomputed set was used, not a recomputed empty set.
    assert "device-install.sh" in examined_names
    downloader.get_selected_nightly_assets.assert_not_called()


def test_malformed_missing_manifest_state_is_ignored(downloader, caplog):
    """A state file whose targets entry is not a mapping is rebuilt from scratch."""
    state_path = downloader.cache_manager.get_cache_file_path(
        constants.FIRMWARE_NIGHTLY_MISSING_MANIFESTS_JSON_FILE
    )
    downloader.cache_manager.atomic_write_json(state_path, {"targets": ["nope"]})

    index_body = _make_nightly_index_body()
    release_body = _make_nightly_release_body(
        boards=("rak4631", "xiao_nrf54l15_lr2021")
    )
    target_bodies = _make_nightly_target_bodies(boards=("rak4631",))
    downloader.cache_manager.get_nightly_index = Mock(return_value=index_body)
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=release_body
    )
    downloader.cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: (
            {}
            if target_id.startswith("xiao_nrf54l15_lr2021-")
            else target_bodies[target_id]
        )
    )

    with caplog.at_level(logging.WARNING, logger="fetchtastic"):
        entries = _require_method(downloader, "fetch_firmware_nightlies")()

    # The corrupt record was not treated as a known absence: the missing
    # manifest warns again and the run still publishes the good variant.
    assert any(f"firmware-rak4631-{BUILD_2_8_0}.uf2" in e["name"] for e in entries)
    assert any(
        "target manifest missing" in record.getMessage() for record in caplog.records
    )
    rebuilt = downloader.cache_manager.read_json(state_path)
    assert rebuilt is not None
    assert set(rebuilt["targets"]) == {f"xiao_nrf54l15_lr2021-{BUILD_2_8_0}"}


def test_missing_manifest_state_save_failure_is_debug_only(downloader, caplog):
    """A failed state write never breaks the nightly listing."""
    downloader.cache_manager.get_nightly_index = Mock(
        return_value=_make_nightly_index_body()
    )
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=_make_nightly_release_body()
    )
    target_bodies = _make_nightly_target_bodies()
    downloader.cache_manager.get_nightly_target_manifest = Mock(
        side_effect=lambda target_id, **_: target_bodies[target_id]
    )
    downloader.cache_manager.atomic_write_json = Mock(return_value=False)

    with caplog.at_level(logging.DEBUG, logger="fetchtastic"):
        entries = _require_method(downloader, "fetch_firmware_nightlies")()

    assert entries, "the listing must still be produced when state cannot persist"
    assert any(
        "Could not persist firmware-nightly missing-manifest state"
        in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelno == logging.ERROR or record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_fetch_firmware_nightlies_raises_when_release_manifest_missing(downloader):
    """A missing release manifest fails closed (CHECK_FAILED), not as empty."""
    downloader.cache_manager.get_nightly_index = Mock(
        return_value=_make_nightly_index_body()
    )
    downloader.cache_manager.get_nightly_release_manifest = Mock(return_value={})

    with pytest.raises(ValueError, match="release manifest missing"):
        _require_method(downloader, "fetch_firmware_nightlies")()


def test_fetch_firmware_nightlies_raises_when_release_manifest_has_no_targets(
    downloader,
):
    """A release manifest without targets fails closed (CHECK_FAILED)."""
    release_body = _make_nightly_release_body()
    release_body["targets"] = []
    downloader.cache_manager.get_nightly_index = Mock(
        return_value=_make_nightly_index_body()
    )
    downloader.cache_manager.get_nightly_release_manifest = Mock(
        return_value=release_body
    )

    with pytest.raises(ValueError, match="has no targets"):
        _require_method(downloader, "fetch_firmware_nightlies")()
